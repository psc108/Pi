from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from pimon.common import ConfigError, load_yaml

DEFAULT_CONFIG_PATH = Path("/etc/pimon/hub.yaml")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


class NodeConfig(BaseModel):
    name: str
    url: str
    token_file: Path
    # The agent's admin token. Set it (and hub `auth`) to manage services on the
    # node from the dashboard.
    admin_token_file: Path | None = None
    # Path to a CA bundle for agents using a private CA; True = system store.
    ca_file: Path | None = None
    verify_tls: bool = True

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError("node name must be 1-63 chars of [A-Za-z0-9_.-]")
        return v

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return v.rstrip("/")


class AuthConfig(BaseModel):
    username: str
    # Produced by `pimon-hub hash-password`.
    password_hash: str


ROLES = ("viewer", "operator", "admin")


class ProxyAuthConfig(BaseModel):
    """Sign-in by a front door (NGINX + Authelia). The hub believes the user
    and group headers only on requests from a trusted proxy address that also
    carry the shared secret: anyone can send a Remote-User header, but only
    the front door knows the secret."""

    secret_file: Path
    trusted_proxies: list[str] = Field(default_factory=lambda: ["127.0.0.1", "::1"])
    user_header: str = "Remote-User"
    groups_header: str = "Remote-Groups"
    name_header: str = "Remote-Name"
    # Authelia group -> pimon role. A signed-in user in none of them is a viewer.
    group_roles: dict[str, str] = Field(
        default_factory=lambda: {
            "admins": "admin",
            "operators": "operator",
            "viewers": "viewer",
        }
    )

    @field_validator("trusted_proxies")
    @classmethod
    def _addrs(cls, v: list[str]) -> list[str]:
        import ipaddress

        for addr in v:
            ipaddress.ip_network(addr, strict=False)
        if not v:
            raise ValueError("trusted_proxies must list the front door's address")
        return v

    @field_validator("group_roles")
    @classmethod
    def _roles(cls, v: dict[str, str]) -> dict[str, str]:
        bad = sorted({r for r in v.values() if r not in ROLES})
        if bad:
            raise ValueError(f"unknown role(s) {bad}; use {', '.join(ROLES)}")
        return {k.strip().lower(): r for k, r in v.items()}


class HubConfig(BaseModel):
    listen_host: str = "0.0.0.0"
    listen_port: int = Field(default=8080, ge=1, le=65535)
    database: Path = Path("/var/lib/pimon/hub.db")
    poll_interval_s: float = Field(default=5.0, ge=1.0, le=300.0)
    info_refresh_s: float = Field(default=600.0, ge=30.0)
    request_timeout_s: float = Field(default=4.0, gt=0)
    retention_days: float = Field(default=7.0, gt=0)
    # Per-device router traffic is sampled on a slower loop than metrics: each
    # poll opens a short USP session to the hub, so once every few minutes.
    router_poll_interval_s: float = Field(default=300.0, ge=30.0, le=3600.0)
    # Password login. With proxy_auth set too, it is accepted only from the
    # hub host itself (e.g. through an SSH tunnel): the way in when the front
    # door is down.
    auth: AuthConfig | None = None
    proxy_auth: ProxyAuthConfig | None = None
    tls_certfile: Path | None = None
    tls_keyfile: Path | None = None
    log_level: str = "info"
    # iperf3 server (`iperf3 -s`) for the network part of a new Pi's
    # assessment, when the node has no stress.peer of its own.
    stress_peer: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$"
    )
    # The cluster CA's root certificate (public; deploy/frontdoor.sh makes it).
    # Join commands pin its SHA-256 so a new Pi can trust the front door.
    ca_file: Path | None = None
    # Disk images ("Images" page). Downloads and uploads are kept here;
    # image_dirs are folders of your own images (.img, .img.xz, .img.gz) that
    # are listed but never changed. The hub can't see /home (its unit has
    # ProtectHome), so use somewhere like /srv/images.
    image_store: Path = Path("/var/lib/pimon/images")
    image_dirs: list[Path] = Field(default_factory=list)
    # A disk written in "join" mode clones pimon from here on first boot.
    pimon_repo: str | None = Field(default=None, pattern=r"^https://[^\s'\"]+$")
    # The hub address new Pis join through. Default: the way you reach the
    # dashboard (the front door's https name, with its CA pinned). Set it when
    # new Pis can't resolve that name, e.g. http://192.168.1.182:8080.
    join_url: str | None = Field(default=None, pattern=r"^https?://[^/\s]+/?$")
    nodes: list[NodeConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _checks(self) -> HubConfig:
        names = [n.name for n in self.nodes]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"duplicate node names: {sorted(dupes)}")
        if (self.tls_certfile is None) != (self.tls_keyfile is None):
            raise ValueError("tls_certfile and tls_keyfile must be set together")
        return self

    @property
    def login_configured(self) -> bool:
        return self.auth is not None or self.proxy_auth is not None

    def control_enabled(self, node: NodeConfig) -> bool:
        """Service control needs both an admin token and dashboard login."""
        return node.admin_token_file is not None and self.login_configured

    @classmethod
    def load(cls, path: Path) -> HubConfig:
        try:
            return cls.model_validate(load_yaml(path))
        except ValidationError as exc:
            raise ConfigError(f"invalid hub config {path}:\n{exc}") from exc
