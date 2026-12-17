"""The software catalogue: what can be installed on a Pi from the dashboard.

An item is a directory, `items/<id>/`, shipped inside the pimon package:

* `item.yaml`  - what it is, the options it asks for, and its apt packages,
                 systemd units and ports (the `Item` model below);
* `install.sh` - optional; configures it after the packages are installed;
* `remove.sh`  - optional; undoes install.sh before the packages are removed;
* anything else the scripts need, such as config templates.

The hub reads the definitions to draw the pages and check the form. Each node's
helper runs its own installed copy: a script is never sent over the network, so
the dashboard can only install what was reviewed and deployed with pimon. The
two copies are matched by `revision`, a hash of the item's files.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from pimon.common import ConfigError, load_yaml

log = logging.getLogger(__name__)

ITEMS_DIR = Path(__file__).parent / "items"
ITEM_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"
_ID_RE = re.compile(ITEM_ID_PATTERN)
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{1,99}$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9:_.@-]{1,128}\.(service|socket|timer)$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
MAX_VALUE_LEN = 255
# Secrets are blanked out of the job log by value; a very short one would
# match unrelated text there.
MIN_SECRET_LEN = 8

OptionValue = str | int | bool


class OptionError(ValueError):
    """A submitted value is not acceptable. Never contains the value itself."""


class Option(BaseModel):
    """One field on the install form, given to the scripts as OPT_<KEY>."""

    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    # addresses: IPv4 addresses, given to the scripts as "a,b,c".
    type: Literal["text", "int", "bool", "choice", "secret", "addresses"] = "text"
    help: str = ""
    required: bool = True
    default: OptionValue | None = None
    choices: list[str] = Field(default_factory=list)  # type choice
    pattern: str | None = None  # text/secret: the whole value must match
    min: int | None = None  # type int
    max: int | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Option:
        if not _KEY_RE.match(self.key):
            raise ValueError(f"option key {self.key!r} must match {_KEY_RE.pattern}")
        if (self.type == "choice") != bool(self.choices):
            raise ValueError(f"{self.key}: choices go with type choice, and only it")
        if self.pattern is not None:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"{self.key}: bad pattern: {exc}") from exc
        if self.default is not None:
            if self.type == "secret":
                raise ValueError(f"{self.key}: a secret must not have a default")
            self.check(self.default)
        return self

    def check(self, value: Any) -> OptionValue:
        """The value, if it is acceptable for this option."""
        if self.type == "bool":
            if not isinstance(value, bool):
                raise OptionError(f"{self.label}: must be on or off")
            return value
        if self.type == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise OptionError(f"{self.label}: must be a whole number")
            if self.min is not None and value < self.min:
                raise OptionError(f"{self.label}: must be at least {self.min}")
            if self.max is not None and value > self.max:
                raise OptionError(f"{self.label}: must be at most {self.max}")
            return value
        if not isinstance(value, str):
            raise OptionError(f"{self.label}: must be text")
        if len(value) > MAX_VALUE_LEN or _CONTROL_CHARS.search(value):
            raise OptionError(
                f"{self.label}: must be one line of at most {MAX_VALUE_LEN} characters"
            )
        if self.type == "addresses":
            return self._addresses(value)
        if self.type == "choice" and value not in self.choices:
            raise OptionError(f"{self.label}: must be one of {', '.join(self.choices)}")
        if self.type == "secret" and len(value) < MIN_SECRET_LEN:
            raise OptionError(
                f"{self.label}: must be at least {MIN_SECRET_LEN} characters"
            )
        if self.pattern is not None and not re.fullmatch(self.pattern, value):
            raise OptionError(f"{self.label}: not in the expected form")
        return value

    def _addresses(self, value: str) -> str:
        try:
            found = [str(ipaddress.IPv4Address(a)) for a in re.split(r"[,\s]+", value)
                     if a]  # fmt: skip
        except ValueError as exc:
            raise OptionError(
                f"{self.label}: must be IP addresses, e.g. 192.168.1.20, 192.168.1.21"
            ) from exc
        return ",".join(dict.fromkeys(found))


class Port(BaseModel):
    model_config = ConfigDict(extra="forbid")

    port: int | None = Field(default=None, ge=1, le=65535)
    # vrrp (a floating address shared by cluster members) has no port number.
    proto: Literal["tcp", "udp", "vrrp"] = "tcp"
    label: str = ""
    # Open it to the Pis listed in this `addresses` option, and only those,
    # instead of to "Allow from". For traffic between cluster members.
    from_option: str | None = None

    @model_validator(mode="after")
    def _numbered(self) -> Port:
        if (self.port is None) != (self.proto == "vrrp"):
            raise ValueError("tcp and udp need a port; vrrp has none")
        if self.proto == "vrrp" and self.from_option is None:
            raise ValueError("vrrp is only for cluster members: set from_option")
        return self

    def __str__(self) -> str:
        return self.proto if self.port is None else f"{self.port}/{self.proto}"


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str = Field(min_length=1, max_length=60)
    version: str = Field(min_length=1, max_length=30)
    category: str = Field(default="Other", min_length=1, max_length=40)
    summary: str = Field(min_length=1, max_length=160)
    description: str = ""
    # What stays on the Pi after "Remove", e.g. databases; shown beforehand.
    keeps: str = ""
    options: list[Option] = Field(default_factory=list)
    packages: list[str] = Field(default_factory=list)  # apt
    units: list[str] = Field(default_factory=list)  # must be active afterwards
    ports: list[Port] = Field(default_factory=list)  # opened in ufw on request
    timeout_min: int = Field(default=30, ge=1, le=180)
    revision: str = ""

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not _ID_RE.match(v):
            raise ValueError(f"item id {v!r} must match {ITEM_ID_PATTERN}")
        return v

    @field_validator("packages")
    @classmethod
    def _packages(cls, v: list[str]) -> list[str]:
        for name in v:
            if not _PACKAGE_RE.match(name):
                raise ValueError(f"{name!r} is not an apt package name")
        return v

    @field_validator("units")
    @classmethod
    def _units(cls, v: list[str]) -> list[str]:
        for name in v:
            if not _UNIT_RE.match(name):
                raise ValueError(f"{name!r} is not a systemd unit name")
        return v

    @model_validator(mode="after")
    def _unique_options(self) -> Item:
        keys = [o.key for o in self.options]
        if len(keys) != len(set(keys)):
            raise ValueError("option keys must be unique")
        lists = {o.key for o in self.options if o.type == "addresses"}
        for p in self.ports:
            if p.from_option is not None and p.from_option not in lists:
                raise ValueError(f"port {p}: {p.from_option!r} is not an "
                                 "addresses option")  # fmt: skip
        return self

    def check_options(self, given: dict[str, Any]) -> dict[str, OptionValue]:
        """Every option's value: submitted, or its default. Raises OptionError."""
        unknown = set(given) - {o.key for o in self.options}
        if unknown:
            raise OptionError(f"unknown option: {', '.join(sorted(unknown))}")
        out: dict[str, OptionValue] = {}
        for opt in self.options:
            value = given.get(opt.key)
            if value is None or value == "":
                value = opt.default
            if value is None:
                if opt.type == "bool":
                    value = False
                elif opt.required:
                    raise OptionError(f"{opt.label}: required")
                else:
                    continue
            out[opt.key] = opt.check(value)
        return out

    def secret_keys(self) -> set[str]:
        return {o.key for o in self.options if o.type == "secret"}


def check_source(value: str) -> str:
    """Who may reach the item's ports: a normalised address or network."""
    try:
        net = ipaddress.ip_network(value.strip(), strict=False)
    except ValueError as exc:
        raise OptionError(
            "Allow from: must be an address or network, e.g. 192.168.1.0/24"
        ) from exc
    if net.prefixlen == 0:
        raise OptionError("Allow from: refusing to open ports to every address")
    return str(net)


def revision_of(path: Path) -> str:
    """Hash of the item's files, so hub and node can tell they mean the same."""
    h = hashlib.sha256()
    for f in sorted(p for p in path.iterdir() if p.is_file()):
        data = f.read_bytes()
        h.update(f"{f.name}\0{len(data)}\0".encode() + data)
    return h.hexdigest()


def load_item(path: Path) -> Item:
    data = load_yaml(path / "item.yaml")
    if "id" in data or "revision" in data:
        raise ConfigError(f"{path}: id and revision are worked out, not written")
    try:
        return Item.model_validate(
            {**data, "id": path.name, "revision": revision_of(path)}
        )
    except ValidationError as exc:
        raise ConfigError(f"invalid catalogue item {path}:\n{exc}") from exc


def load_items(items_dir: Path | None = None) -> dict[str, Item]:
    """Every valid item by id. A broken one is logged and left out, so it
    can't take the rest of the catalogue (or the hub) down with it."""
    items_dir = items_dir or ITEMS_DIR
    out: dict[str, Item] = {}
    if not items_dir.is_dir():
        return out
    for path in sorted(p for p in items_dir.iterdir() if (p / "item.yaml").is_file()):
        try:
            out[path.name] = load_item(path)
        except (ConfigError, OSError) as exc:
            log.error("catalogue: skipping %s: %s", path.name, exc)
    return out
