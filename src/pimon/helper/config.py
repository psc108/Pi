from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from pimon.common import ConfigError, load_yaml

DEFAULT_CONFIG_PATH = Path("/etc/pimon/helper.yaml")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9:_.@-]{1,128}\.service$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")


class ServiceConfig(BaseModel):
    """One service the helper may control. Nothing outside this list is reachable."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["generic", "unbound"] = "generic"
    unit: str
    # file id -> absolute path. Only these files can be read or replaced.
    config_files: dict[str, Path] = Field(default_factory=dict)
    # Run after a new file is written; non-zero exit rejects the change.
    # Default: unbound-checkconf for kind unbound, no validation for generic.
    validate_command: list[str] | None = None
    # Default: systemctl reload <unit>.
    reload_command: list[str] | None = None
    # unbound kind only: used for cache flushes and statistics.
    control_command: list[str] = Field(default_factory=lambda: ["unbound-control"])
    # How long the unit must stay active after start/restart/reload.
    settle_s: float = Field(default=2.0, ge=0.0, le=60.0)

    @field_validator("unit")
    @classmethod
    def _unit(cls, v: str) -> str:
        if not _UNIT_RE.match(v):
            raise ValueError("unit must be a systemd service name ending in .service")
        return v

    @field_validator("config_files")
    @classmethod
    def _files(cls, v: dict[str, Path]) -> dict[str, Path]:
        for file_id, path in v.items():
            if not NAME_RE.match(file_id):
                raise ValueError(
                    f"config file id {file_id!r} must match {NAME_RE.pattern}"
                )
            if not path.is_absolute():
                raise ValueError(f"config file {file_id}: path must be absolute")
        return v

    @field_validator("validate_command", "reload_command", "control_command")
    @classmethod
    def _cmd(cls, v: list[str] | None) -> list[str] | None:
        if v is not None and (not v or not all(isinstance(a, str) and a for a in v)):
            raise ValueError("command must be a non-empty list of strings")
        return v

    def effective_validate_command(self) -> list[str] | None:
        if self.validate_command is not None:
            return self.validate_command
        return ["unbound-checkconf"] if self.kind == "unbound" else None

    def effective_reload_command(self) -> list[str]:
        return self.reload_command or ["systemctl", "reload", self.unit]


class DeployConfig(BaseModel):
    """Self-update of pimon from a git checkout on the node."""

    model_config = ConfigDict(extra="forbid")

    # Checkout to deploy from. git runs here as `user` (the owner), never root.
    repo: Path
    user: str
    remote: str = "origin"
    branch: str = "main"
    # install.sh argument lists, run as root in order. Default: inferred from
    # what is installed (agent.yaml -> agent with control, hub.yaml -> hub).
    install: list[list[str]] | None = None
    state_dir: Path = Path("/var/lib/pimon-helper/deploy")

    @field_validator("repo", "state_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v

    @field_validator("user")
    @classmethod
    def _user(cls, v: str) -> str:
        if not _USER_RE.match(v):
            raise ValueError("user must be a valid Unix user name")
        return v

    @field_validator("remote", "branch")
    @classmethod
    def _ref(cls, v: str) -> str:
        if not _REF_RE.match(v) or ".." in v or v.endswith((".", "/", ".lock")):
            raise ValueError(f"invalid git remote/branch name {v!r}")
        return v

    @field_validator("install")
    @classmethod
    def _install(cls, v: list[list[str]] | None) -> list[list[str]] | None:
        if v is not None and not all(step and all(a for a in step) for step in v):
            raise ValueError("install must be a list of non-empty argument lists")
        return v


class OsUpdateConfig(BaseModel):
    """Operating-system package updates (apt) from the dashboard."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    # Raspberry Pi OS recommends full-upgrade; "upgrade" never removes or adds
    # packages, so kernel/firmware transitions can be held back with it.
    mode: Literal["full-upgrade", "upgrade"] = "full-upgrade"
    # Let the dashboard reboot the node (e.g. after a kernel update).
    allow_reboot: bool = True
    state_dir: Path = Path("/var/lib/pimon-helper/os")

    @field_validator("state_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v


class StressConfig(BaseModel):
    """Hardware stress test from the dashboard."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    # Stop the run when the SoC reaches this; 85 C is the Pi's rated maximum.
    temp_limit_c: float = Field(default=85.0, ge=50.0, le=90.0)
    hold_s: int = Field(default=300, ge=60, le=3600)  # per area, once at target
    burnin_s: int = Field(default=1800, ge=0, le=14400)  # 0 = no burn-in
    # iperf3 server for the network test (`iperf3 -s` on another machine).
    peer: str | None = None
    port: int = Field(default=5201, ge=1, le=65535)
    state_dir: Path = Path("/var/lib/pimon-helper/stress")
    # Scratch space for the storage test: must be on the disk being tested.
    work_dir: Path = Path("/var/tmp")

    @field_validator("state_dir", "work_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v


class ImagingConfig(BaseModel):
    """Writing disk images from the hub's store to disks on this node."""

    model_config = ConfigDict(extra="forbid")

    # Only disks with nothing on them in use (not the one the node runs
    # from) are ever offered; turn it off to refuse writes altogether.
    enabled: bool = True
    state_dir: Path = Path("/var/lib/pimon-helper/image")

    @field_validator("state_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v


class WifiConfig(BaseModel):
    """Wi-Fi radios ("Wi-Fi" card): client, access point and monitor roles.

    Client and access-point roles are NetworkManager keyfiles the helper
    writes; virtual interfaces and monitor mode are rebuilt at boot and on
    replug by pimon-wifi.service from `state_file`.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    state_file: Path = Path("/etc/pimon/wifi.json")
    nm_connections_dir: Path = Path("/etc/NetworkManager/system-connections")
    nm_conf_file: Path = Path("/etc/NetworkManager/conf.d/90-pimon-wifi.conf")
    # Regulatory country, applied when cfg80211 loads (next boot).
    country_file: Path = Path("/etc/modprobe.d/pimon-wifi-country.conf")

    @field_validator("state_file", "nm_connections_dir", "nm_conf_file", "country_file")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v


class KismetConfig(BaseModel):
    """Kismet wireless capture ("Kismet" card), reached through the front door.

    Kismet binds to loopback; the hub's NGINX front door proxies the path
    prefix to it behind Authelia (admins only). pimon starts and stops it and
    hands it a radio to capture from, releasing the radio when it stops.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    # Rewritten by pimon on each start (source line and httpd settings).
    config_file: Path = Path("/etc/kismet/kismet_site.conf")
    log_dir: Path = Path("/var/lib/pimon-helper/kismet/logs")
    state_dir: Path = Path("/var/lib/pimon-helper/kismet")
    # Loopback only: the front door is the sole way in.
    bind: str = "127.0.0.1:2501"
    # Served under this path by NGINX; Kismet builds its URLs with it.
    httpd_prefix: str = "/kismet"
    # Unix user to run Kismet as; null (the default) runs it as root, which
    # is reliable on a dedicated Pi. The kismet package makes a `kismet`
    # group, not a user, so do not default to a `kismet` user.
    user: str | None = None

    @field_validator("config_file", "log_dir", "state_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v

    @field_validator("bind")
    @classmethod
    def _bind(cls, v: str) -> str:
        host, _, port = v.rpartition(":")
        if not host or not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError("bind must be host:port")
        return v

    @field_validator("httpd_prefix")
    @classmethod
    def _prefix(cls, v: str) -> str:
        if not re.fullmatch(r"/[A-Za-z0-9_-]{1,32}", v):
            raise ValueError("httpd_prefix must be like /kismet")
        return v

    @field_validator("user")
    @classmethod
    def _user(cls, v: str | None) -> str | None:
        if v is not None and not _USER_RE.match(v):
            raise ValueError("user must be a valid Unix user name")
        return v


class WToolsConfig(BaseModel):
    """Wireless analysis tools ("Wireless tools" card): install/update/remove
    aircrack-ng, tshark, hcxdumptool, hcxtools and tcpdump from the dashboard.

    These are standard Debian packages (no extra apt repo). The card only adds
    and removes them and shows what is present; capturing with them is layered
    on top and shares the adapter with Kismet's claim model.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    state_dir: Path = Path("/var/lib/pimon-helper/wtools")

    @field_validator("state_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v


class CaptureConfig(BaseModel):
    """Passive packet capture ("Packet capture" card): tcpdump/tshark to a pcap.

    Shares the adapter with Kismet through the same claim model. Captures run
    until stopped, with `max_seconds` as a safety cap; pcaps land in `out_dir`
    (world-readable, so the agent can stream them to the browser).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    state_dir: Path = Path("/var/lib/pimon-helper/capture")
    # Pcaps live OUTSIDE the helper's 0700 state dir so the agent (user pimon)
    # can read and stream them: this dir is created 0755 and files are 0644.
    out_dir: Path = Path("/var/lib/pimon-captures")
    # A forgotten capture stops itself after this long (systemd RuntimeMaxSec).
    max_seconds: int = Field(default=3600, ge=30, le=86400)
    # Keep at most this many pcaps; oldest are pruned on stop.
    keep: int = Field(default=50, ge=1, le=1000)

    @field_validator("state_dir", "out_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v


class CatalogueConfig(BaseModel):
    """Installing software from the catalogue ("Catalogue" page).

    Only items shipped with this node's own pimon can be installed; see
    pimon.catalogue.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    state_dir: Path = Path("/var/lib/pimon-helper/catalogue")

    @field_validator("state_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v


class KiwixConfig(BaseModel):
    """ZIM file downloads for the Kiwix catalogue item ("ZIM files" on its page).

    Files go to the item's own library folder; this only turns the downloads on
    or off and says where the job keeps its state.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    state_dir: Path = Path("/var/lib/pimon-helper/kiwix")

    @field_validator("state_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v


class RouterConfig(BaseModel):
    """BT/EE Smart Hub administration over USP ("Router" card).

    Connection settings and the admin password are entered from the dashboard
    and stored by the helper under `state_dir` (0600, password never returned),
    not here. This only governs whether the feature is on and the USP timeout.
    """

    model_config = ConfigDict(extra="forbid")

    # Off by default: enable on the one LAN node that manages the router
    # (e.g. the front door) with `router: {enabled: true}` in its helper.yaml.
    enabled: bool = False
    state_dir: Path = Path("/var/lib/pimon-helper/router")
    usp_timeout_s: float = Field(default=20.0, ge=1.0, le=120.0)
    backups_keep: int = Field(default=20, ge=1, le=500)

    @field_validator("state_dir")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        if not v.is_absolute():
            raise ValueError("path must be absolute")
        return v


class UnitsConfig(BaseModel):
    """Failed systemd units ("Failed units" page): inspect, restart, clear.
    Only units systemd reports as failed at the time are ever acted on."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    # How long `systemctl restart` may take, and how long the unit must then
    # stay up before the restart counts as a success.
    timeout_s: float = Field(default=90.0, ge=5.0, le=240.0)
    settle_s: float = Field(default=3.0, ge=0.0, le=30.0)


class HelperConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Unix user allowed to connect besides root (the agent's service user).
    client_user: str = "pimon"
    backup_dir: Path = Path("/var/lib/pimon-helper/backups")
    backups_keep: int = Field(default=20, ge=1, le=1000)
    max_file_bytes: int = Field(default=256 * 1024, ge=1024, le=1024 * 1024)
    services: dict[str, ServiceConfig] = Field(default_factory=dict)
    deploy: DeployConfig | None = None
    os_updates: OsUpdateConfig = Field(default_factory=OsUpdateConfig)
    stress: StressConfig = Field(default_factory=StressConfig)
    imaging: ImagingConfig = Field(default_factory=ImagingConfig)
    wifi: WifiConfig = Field(default_factory=WifiConfig)
    kismet: KismetConfig = Field(default_factory=KismetConfig)
    wtools: WToolsConfig = Field(default_factory=WToolsConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    router: RouterConfig = Field(default_factory=RouterConfig)
    catalogue: CatalogueConfig = Field(default_factory=CatalogueConfig)
    kiwix: KiwixConfig = Field(default_factory=KiwixConfig)
    units: UnitsConfig = Field(default_factory=UnitsConfig)

    @model_validator(mode="after")
    def _names(self) -> HelperConfig:
        for name in self.services:
            if not NAME_RE.match(name):
                raise ValueError(f"service name {name!r} must match {NAME_RE.pattern}")
        return self

    @classmethod
    def load(cls, path: Path) -> HelperConfig:
        try:
            return cls.model_validate(load_yaml(path))
        except ValidationError as exc:
            raise ConfigError(f"invalid helper config {path}:\n{exc}") from exc
