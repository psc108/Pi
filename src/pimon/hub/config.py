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


class HubConfig(BaseModel):
    listen_host: str = "0.0.0.0"
    listen_port: int = Field(default=8080, ge=1, le=65535)
    database: Path = Path("/var/lib/pimon/hub.db")
    poll_interval_s: float = Field(default=5.0, ge=1.0, le=300.0)
    info_refresh_s: float = Field(default=600.0, ge=30.0)
    request_timeout_s: float = Field(default=4.0, gt=0)
    retention_days: float = Field(default=7.0, gt=0)
    auth: AuthConfig | None = None
    tls_certfile: Path | None = None
    tls_keyfile: Path | None = None
    log_level: str = "info"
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

    def control_enabled(self, node: NodeConfig) -> bool:
        """Service control needs both an admin token and dashboard login."""
        return node.admin_token_file is not None and self.auth is not None

    @classmethod
    def load(cls, path: Path) -> HubConfig:
        try:
            return cls.model_validate(load_yaml(path))
        except ValidationError as exc:
            raise ConfigError(f"invalid hub config {path}:\n{exc}") from exc
