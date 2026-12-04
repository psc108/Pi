"""Helpers shared by agent and hub."""

from __future__ import annotations

import logging
import stat
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)


class ConfigError(Exception):
    """Raised for unreadable or invalid configuration."""


def load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text())
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return data


def read_secret(path: Path) -> str:
    """Read a token file, warning if it is readable by everyone."""
    try:
        mode = path.stat().st_mode
        secret = path.read_text().strip()
    except OSError as exc:
        raise ConfigError(f"cannot read secret {path}: {exc}") from exc
    if mode & stat.S_IROTH:
        log.warning("secret file %s is world-readable; chmod 640 it", path)
    if len(secret) < 32:
        raise ConfigError(f"secret in {path} is shorter than 32 characters")
    return secret
