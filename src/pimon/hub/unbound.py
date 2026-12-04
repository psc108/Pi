"""Structured unbound settings <-> the pimon-managed drop-in file.

The dashboard's forms edit an `UnboundRecords` model. It is rendered to a
config file in a fixed, simple layout, and parsed back from that layout. Every
value is validated against a strict grammar so form input can never smuggle in
extra directives (quotes, newlines, `include:` and so on). Anything outside the
grammar is rejected on parse, pointing the user at the raw editor.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

HEADER = (
    "# Managed by pimon (dashboard: Records). Edits made here by hand are\n"
    "# overwritten the next time records are saved from the dashboard; put\n"
    "# custom settings in the raw 'custom' file instead.\n"
)

RecordType = Literal["A", "AAAA", "CNAME", "TXT", "MX", "SRV", "PTR"]
ZoneType = Literal[
    "static",
    "transparent",
    "typetransparent",
    "redirect",
    "refuse",
    "deny",
    "inform",
    "always_nxdomain",
    "always_refuse",
    "always_transparent",
    "nodefault",
]
AccessAction = Literal[
    "allow",
    "allow_setrd",
    "allow_snoop",
    "deny",
    "refuse",
    "deny_non_local",
    "refuse_non_local",
]

_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?"
_DNAME_RE = re.compile(rf"^(?:{_LABEL}\.)*{_LABEL}\.?$")
_TXT_RE = re.compile(r"^[\x20-\x7e]{1,255}$")
_FWD_RE = re.compile(
    r"^(?P<ip>[0-9A-Fa-f:.]+)(?:@(?P<port>\d{1,5}))?(?:#(?P<tls>\S+))?$"
)


class UnboundParseError(ValueError):
    def __init__(self, line: int, text: str, reason: str) -> None:
        super().__init__(f"line {line}: {reason}: {text.strip()!r}")
        self.line = line
        self.reason = reason


def dns_name(value: str, allow_root: bool = False) -> str:
    """Validate and normalise to lower-case, fully qualified (trailing dot)."""
    v = value.strip().lower()
    if v == ".":
        if allow_root:
            return "."
        raise ValueError("the root zone '.' is not allowed here")
    if not v or len(v.rstrip(".")) > 253 or not _DNAME_RE.match(v):
        raise ValueError(f"invalid DNS name {value!r}")
    return v if v.endswith(".") else v + "."


def _hostname(value: str) -> str:
    return dns_name(value).rstrip(".")


def _uint16(value: str, what: str) -> int:
    if not value.isdigit() or int(value) > 65535:
        raise ValueError(f"{what} must be 0-65535")
    return int(value)


def normalise_value(rtype: str, value: str) -> str:
    v = value.strip()
    if rtype == "A":
        return str(ipaddress.IPv4Address(v))
    if rtype == "AAAA":
        return str(ipaddress.IPv6Address(v))
    if rtype in ("CNAME", "PTR"):
        return dns_name(v)
    if rtype == "MX":
        parts = v.split()
        if len(parts) != 2:
            raise ValueError("MX value must be '<preference> <mail host>'")
        return f"{_uint16(parts[0], 'MX preference')} {dns_name(parts[1])}"
    if rtype == "SRV":
        parts = v.split()
        if len(parts) != 4:
            raise ValueError("SRV value must be '<priority> <weight> <port> <target>'")
        nums = [_uint16(p, "SRV field") for p in parts[:3]]
        return f"{nums[0]} {nums[1]} {nums[2]} {dns_name(parts[3])}"
    if rtype == "TXT":
        if not _TXT_RE.match(v) or any(c in v for c in "\"'\\"):
            raise ValueError(
                "TXT must be 1-255 printable ASCII characters "
                "without quotes or backslashes"
            )
        return v
    raise ValueError(f"unsupported record type {rtype}")


class Record(BaseModel):
    name: str
    type: RecordType = "A"
    value: str
    ttl: int = Field(default=3600, ge=0, le=604800)
    # A/AAAA only: also answer reverse (PTR) lookups for the address.
    ptr: bool = False

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return dns_name(v)

    @model_validator(mode="after")
    def _value(self) -> Record:
        try:
            self.value = normalise_value(self.type, self.value)
        except ValueError as exc:
            raise ValueError(f"value: {exc}") from None
        if self.ptr and self.type not in ("A", "AAAA"):
            raise ValueError("ptr can only be set on A and AAAA records")
        return self


class LocalZone(BaseModel):
    name: str
    type: ZoneType = "static"

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return dns_name(v)


class ForwardZone(BaseModel):
    name: str = "."
    addrs: list[str] = Field(min_length=1, max_length=16)
    tls: bool = False

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return dns_name(v, allow_root=True)

    @field_validator("addrs")
    @classmethod
    def _addrs(cls, v: list[str]) -> list[str]:
        out = []
        for raw in v:
            m = _FWD_RE.match(raw.strip())
            if not m:
                raise ValueError(f"invalid upstream {raw!r}; use IP[@port][#tls-name]")
            addr = str(ipaddress.ip_address(m["ip"]))
            if m["port"]:
                port = _uint16(m["port"], "port")
                if port == 0:
                    raise ValueError("port must be 1-65535")
                addr += f"@{port}"
            if m["tls"]:
                addr += f"#{_hostname(m['tls'])}"
            out.append(addr)
        return out


class AccessRule(BaseModel):
    netblock: str
    action: AccessAction = "allow"

    @field_validator("netblock")
    @classmethod
    def _net(cls, v: str) -> str:
        return str(ipaddress.ip_network(v.strip(), strict=False))


class UnboundRecords(BaseModel):
    access_control: list[AccessRule] = Field(default_factory=list, max_length=500)
    local_zones: list[LocalZone] = Field(default_factory=list, max_length=1000)
    records: list[Record] = Field(default_factory=list, max_length=5000)
    forward_zones: list[ForwardZone] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def _unique(self) -> UnboundRecords:
        for what, names in (
            ("forward zone", [z.name for z in self.forward_zones]),
            ("local zone", [z.name for z in self.local_zones]),
        ):
            dupes = sorted({n for n in names if names.count(n) > 1})
            if dupes:
                raise ValueError(f"duplicate {what}: {', '.join(dupes)}")
        return self


def render(model: UnboundRecords) -> str:
    lines = [HEADER.rstrip("\n")]
    server: list[str] = []
    for rule in model.access_control:
        server.append(f"access-control: {rule.netblock} {rule.action}")
    for zone in model.local_zones:
        server.append(f'local-zone: "{zone.name}" {zone.type}')
    for r in model.records:
        if r.type == "TXT":
            server.append(f"local-data: '{r.name} {r.ttl} IN TXT \"{r.value}\"'")
        else:
            server.append(f'local-data: "{r.name} {r.ttl} IN {r.type} {r.value}"')
        if r.ptr:
            server.append(f'local-data-ptr: "{r.value} {r.name}"')
    if server:
        lines += ["", "server:"] + [f"    {s}" for s in server]
    for fz in model.forward_zones:
        lines += ["", "forward-zone:", f'    name: "{fz.name}"']
        lines += [f"    forward-addr: {a}" for a in fz.addrs]
        if fz.tls:
            lines.append("    forward-tls-upstream: yes")
    return "\n".join(lines) + "\n"


_P = {
    "access": re.compile(r"^access-control:\s+(\S+)\s+(\S+)$"),
    "zone": re.compile(r'^local-zone:\s+"([^"\s]+)"\s+(\S+)$'),
    "data": re.compile(
        r'^local-data:\s+"(\S+) (\d+) IN (A|AAAA|CNAME|MX|SRV|PTR) ([^"]+)"$'
    ),
    "txt": re.compile(r"""^local-data:\s+'(\S+) (\d+) IN TXT "([^"']*)"'$"""),
    "ptr": re.compile(r'^local-data-ptr:\s+"(\S+) (\S+)"$'),
    "fname": re.compile(r'^name:\s+"([^"\s]+)"$'),
    "faddr": re.compile(r"^forward-addr:\s+(\S+)$"),
    "ftls": re.compile(r"^forward-tls-upstream:\s+(yes|no)$"),
}


def parse(text: str) -> UnboundRecords:
    """Parse a file produced by render(). Raises UnboundParseError otherwise."""
    section: str | None = None
    access: list[dict[str, str]] = []
    zones: list[dict[str, str]] = []
    records: list[dict[str, object]] = []
    forwards: list[dict[str, object]] = []

    for no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line == "server:":
            section = "server"
            continue
        if line == "forward-zone:":
            section = "forward"
            forwards.append({"name": None, "addrs": [], "tls": False})
            continue
        if section == "server":
            if m := _P["access"].match(line):
                access.append({"netblock": m[1], "action": m[2]})
            elif m := _P["zone"].match(line):
                zones.append({"name": m[1], "type": m[2]})
            elif m := _P["data"].match(line):
                records.append(
                    {"name": m[1], "ttl": int(m[2]), "type": m[3], "value": m[4]}
                )
            elif m := _P["txt"].match(line):
                records.append(
                    {"name": m[1], "ttl": int(m[2]), "type": "TXT", "value": m[3]}
                )
            elif m := _P["ptr"].match(line):
                prev = records[-1] if records else None
                if (
                    prev is None
                    or prev["type"] not in ("A", "AAAA")
                    or prev["value"] != m[1]
                    or prev["name"] != m[2]
                ):
                    raise UnboundParseError(
                        no, raw, "local-data-ptr does not follow its A/AAAA record"
                    )
                prev["ptr"] = True
            else:
                raise UnboundParseError(
                    no, raw, "not a setting the Records editor manages"
                )
        elif section == "forward":
            fz = forwards[-1]
            if m := _P["fname"].match(line):
                fz["name"] = m[1]
            elif m := _P["faddr"].match(line):
                fz["addrs"].append(m[1])  # type: ignore[union-attr]
            elif m := _P["ftls"].match(line):
                fz["tls"] = m[1] == "yes"
            else:
                raise UnboundParseError(
                    no, raw, "not a forward-zone setting the editor manages"
                )
        else:
            raise UnboundParseError(
                no, raw, "setting outside a server: or forward-zone: block"
            )

    for fz in forwards:
        if fz["name"] is None:
            raise UnboundParseError(0, "forward-zone:", "forward-zone without a name")
    try:
        return UnboundRecords.model_validate(
            {
                "access_control": access,
                "local_zones": zones,
                "records": records,
                "forward_zones": forwards,
            }
        )
    except ValueError as exc:
        raise UnboundParseError(0, "", f"invalid value in file: {exc}") from exc
