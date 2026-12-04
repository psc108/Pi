from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field, ValidationError, model_validator

from pimon.common import ConfigError, load_yaml

DEFAULT_CONFIG_PATH = Path("/etc/pimon/agent.yaml")


class AgentConfig(BaseModel):
    listen_host: str = "0.0.0.0"
    listen_port: int = Field(default=9101, ge=1, le=65535)
    token_file: Path = Path("/etc/pimon/agent.token")
    # Separate token for service control (start/stop, config changes). Unset =
    # the control API is not served at all and the agent stays read-only.
    admin_token_file: Path | None = None
    helper_socket: Path = Path("/run/pimon/helper.sock")
    sample_interval_s: float = Field(default=5.0, ge=1.0, le=300.0)
    slow_interval_s: float = Field(default=60.0, ge=10.0)
    updates_interval_s: float = Field(default=3600.0, ge=300.0)
    tls_certfile: Path | None = None
    tls_keyfile: Path | None = None
    log_level: str = "info"

    @model_validator(mode="after")
    def _tls_pair(self) -> AgentConfig:
        if (self.tls_certfile is None) != (self.tls_keyfile is None):
            raise ValueError("tls_certfile and tls_keyfile must be set together")
        if (
            self.admin_token_file is not None
            and self.admin_token_file == self.token_file
        ):
            raise ValueError("admin_token_file must differ from token_file")
        return self

    @classmethod
    def load(cls, path: Path) -> AgentConfig:
        try:
            return cls.model_validate(load_yaml(path))
        except ValidationError as exc:
            raise ConfigError(f"invalid agent config {path}:\n{exc}") from exc
