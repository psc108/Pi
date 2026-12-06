"""Image profiles: kernel, boot and system settings applied when a disk is written.

A profile is a reusable set of changes, kept on the hub and picked on the
Write image page. Nothing in the stored image changes; the node applies it to
the freshly written disk:

* on the boot partition, straight away: lines added to `config.txt` (in a
  marked block that is replaced, not duplicated) and kernel command line
  options added to or removed from `cmdline.txt`;
* on the first boot, once the network is up (`pimon-profile.service`):
  files, sysctl settings, kernel modules to load or block, apt packages and
  commands, then a reboot if the profile asks for one.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import shlex
import sqlite3
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from pimon.hub.control import require_csrf_header
from pimon.hub.firstboot import REBOOT_FLAG, REBOOT_IF_ASKED, Oneshot
from pimon.hub.store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS image_profiles (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    spec        TEXT NOT NULL,
    updated     REAL NOT NULL,
    updated_by  TEXT
);
"""

_CMDLINE_TOKEN = r"^[A-Za-z0-9_.:,=/+@-]{1,200}$"
_NAME = r"^[A-Za-z0-9_-]{1,64}$"


class ProfileFile(BaseModel):
    path: str = Field(
        pattern=r"^/(etc|usr/local|opt|srv|home|root|var/lib)/[A-Za-z0-9._/+@-]{1,200}$"
    )
    content: str = Field(max_length=64 * 1024)
    mode: str = Field(default="0644", pattern=r"^0?[0-7]{3}$")

    @field_validator("path")
    @classmethod
    def _no_dots(cls, v: str) -> str:
        if "/../" in v or v.endswith("/..") or "//" in v:
            raise ValueError("path must not contain .. or //")
        return v


class Profile(BaseModel):
    """What a profile changes. Every list is applied in order."""

    config_txt: list[str] = Field(default_factory=list, max_length=100)
    cmdline_add: list[str] = Field(default_factory=list, max_length=40)
    cmdline_remove: list[str] = Field(default_factory=list, max_length=40)
    sysctl: dict[str, str] = Field(default_factory=dict, max_length=50)
    modules: list[str] = Field(default_factory=list, max_length=40)
    blacklist: list[str] = Field(default_factory=list, max_length=40)
    packages: list[str] = Field(default_factory=list, max_length=100)
    files: list[ProfileFile] = Field(default_factory=list, max_length=20)
    commands: list[str] = Field(default_factory=list, max_length=50)
    # Reboot once first-boot setup is done (needed for modules, EEPROM).
    reboot: bool = False

    @field_validator("config_txt")
    @classmethod
    def _config_lines(cls, v: list[str]) -> list[str]:
        for line in v:
            if len(line) > 200 or "\n" in line or "\r" in line:
                raise ValueError("config.txt lines: one line each, up to 200 chars")
        return [line.rstrip() for line in v]

    @field_validator("cmdline_add", "cmdline_remove")
    @classmethod
    def _tokens(cls, v: list[str]) -> list[str]:
        import re

        out = [t.strip() for t in v if t.strip()]
        for t in out:
            if not re.match(_CMDLINE_TOKEN, t):
                raise ValueError(f"not a kernel command line option: {t!r}")
        return out

    @field_validator("sysctl")
    @classmethod
    def _sysctl(cls, v: dict[str, str]) -> dict[str, str]:
        import re

        for k, val in v.items():
            if not re.match(r"^[a-z0-9_.\-/]{1,100}$", k):
                raise ValueError(f"not a sysctl key: {k!r}")
            if "\n" in val or len(val) > 200:
                raise ValueError(f"sysctl {k}: one short line")
        return v

    @field_validator("modules", "blacklist")
    @classmethod
    def _modules(cls, v: list[str]) -> list[str]:
        import re

        out = [m.strip() for m in v if m.strip()]
        for m in out:
            if not re.match(r"^[A-Za-z0-9_-]{1,64}$", m):
                raise ValueError(f"not a kernel module name: {m!r}")
        return out

    @field_validator("packages")
    @classmethod
    def _packages(cls, v: list[str]) -> list[str]:
        import re

        out = [p.strip() for p in v if p.strip()]
        for p in out:
            if not re.match(r"^[a-z0-9][a-z0-9+.-]{0,100}$", p):
                raise ValueError(f"not an apt package name: {p!r}")
        return out

    @field_validator("commands")
    @classmethod
    def _commands(cls, v: list[str]) -> list[str]:
        out = [c.rstrip() for c in v if c.strip()]
        for c in out:
            if "\n" in c or len(c) > 1000:
                raise ValueError("commands: one line each, up to 1000 chars")
        return out

    def needs_first_boot(self) -> bool:
        return bool(
            self.sysctl or self.modules or self.blacklist or self.packages
            or self.files or self.commands or self.reboot
        )  # fmt: skip


def boot_edits(profile: Profile, name: str) -> dict[str, Any] | None:
    """What the helper changes on the boot partition."""
    if not (profile.config_txt or profile.cmdline_add or profile.cmdline_remove):
        return None
    return {
        "name": name,
        "config_txt": profile.config_txt,
        "cmdline_add": profile.cmdline_add,
        "cmdline_remove": profile.cmdline_remove,
    }


PROFILE_UNIT = """[Unit]
Description=pimon first boot: apply the image profile
Wants=network-online.target
After=network-online.target time-sync.target
Before=pimon-firstboot.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/pimon-profile
TimeoutStartSec=2h

[Install]
WantedBy=multi-user.target
"""


def profile_script(profile: Profile, name: str, reboot_self: bool) -> str:
    """Runs once with the network up. Each step is logged; a failing command
    is reported and the rest still run (a half-applied profile is easier to
    finish by hand than one that keeps retrying)."""
    q = shlex.quote
    lines = [
        "#!/bin/bash",
        f"# Written by pimon: first-boot part of image profile {name!r}. Runs once.",
        "set -uo pipefail",
        "exec >>/var/log/pimon-firstboot.log 2>&1",
        f'echo "[$(date -Is)] pimon profile {name}: starting"',
        'step() { echo "+ $*"; "$@" || echo "  ^ failed (exit $?)"; }',
    ]
    for f in profile.files:
        # A heredoc with a terminator the content can't contain.
        end = "PIMON_EOF_" + secrets.token_hex(8)
        lines += [
            f"install -d -m 755 {q(f.path.rsplit('/', 1)[0] or '/')}",
            f"cat >{q(f.path)} <<'{end}'",
            f.content.removesuffix("\n"),
            end,
            f"chmod {f.mode} {q(f.path)}",
            f'echo "  wrote {f.path}"',
        ]
    if profile.sysctl:
        body = "".join(f"{k} = {v}\n" for k, v in profile.sysctl.items())
        lines += [
            f"printf '%s' {q(body)} >/etc/sysctl.d/90-pimon-profile.conf",
            "step sysctl --system",
        ]
    if profile.modules:
        body = "".join(f"{m}\n" for m in profile.modules)
        lines += [
            f"printf '%s' {q(body)} >/etc/modules-load.d/pimon-profile.conf",
            *(f"step modprobe {q(m)}" for m in profile.modules),
        ]
    if profile.blacklist:
        body = "".join(f"blacklist {m}\n" for m in profile.blacklist)
        lines.append(f"printf '%s' {q(body)} >/etc/modprobe.d/pimon-profile.conf")
    if profile.packages:
        pkgs = " ".join(q(p) for p in profile.packages)
        lines += [
            "export DEBIAN_FRONTEND=noninteractive",
            "for _ in $(seq 1 60); do apt-get update -y && break; sleep 10; done",
            f"step apt-get install -y --no-install-recommends {pkgs}",
        ]
    for c in profile.commands:
        lines.append(f"step bash -c {q(c)}")
    if profile.reboot or profile.blacklist:
        lines += ["install -d -m 755 /var/lib/pimon-firstboot", f"touch {REBOOT_FLAG}"]
    lines += [
        "systemctl disable pimon-profile.service",
        "rm -f /etc/systemd/system/pimon-profile.service /usr/local/sbin/pimon-profile",
        f'echo "[$(date -Is)] pimon profile {name}: done"',
    ]
    if reboot_self:
        lines.append(REBOOT_IF_ASKED.rstrip("\n"))
    return "\n".join(lines) + "\n"


def profile_oneshot(profile: Profile, name: str, reboot_self: bool) -> Oneshot | None:
    if not profile.needs_first_boot():
        return None
    return Oneshot("pimon-profile", profile_script(profile, name, reboot_self),
                   PROFILE_UNIT)  # fmt: skip


# ---------------------------------------------------------------- storage


class ProfileBody(BaseModel):
    name: str = Field(pattern=_NAME)
    description: str = Field(default="", max_length=500)
    spec: Profile


class Profiles:
    def __init__(self, store: Store) -> None:
        self.store = store
        store.executescript(SCHEMA)

    def _row(self, r: tuple[Any, ...]) -> dict[str, Any]:
        keys = ("id", "name", "description", "spec", "updated", "updated_by")
        row = dict(zip(keys, r, strict=True))
        row["spec"] = json.loads(row["spec"])
        return row

    def list(self) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT id, name, description, spec, updated, updated_by "
            "FROM image_profiles ORDER BY name"
        )
        return [self._row(r) for r in rows]

    def get(self, profile_id: int) -> dict[str, Any] | None:
        rows = self.store.query(
            "SELECT id, name, description, spec, updated, updated_by "
            "FROM image_profiles WHERE id = ?",
            (profile_id,),
        )
        return self._row(rows[0]) if rows else None

    def save(self, body: ProfileBody, user: str | None, pid: int | None = None) -> int:
        spec = body.spec.model_dump_json()
        try:
            if pid is None:
                new = self.store.execute(
                    "INSERT INTO image_profiles (name, description, spec, updated, "
                    "updated_by) VALUES (?, ?, ?, ?, ?)",
                    (body.name, body.description, spec, time.time(), user),
                )
                assert new is not None
                return new
            if self.get(pid) is None:
                raise HTTPException(404, "no such profile")
            self.store.execute(
                "UPDATE image_profiles SET name = ?, description = ?, spec = ?, "
                "updated = ?, updated_by = ? WHERE id = ?",
                (body.name, body.description, spec, time.time(), user, pid),
            )
            return pid
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, f"a profile called {body.name} exists") from exc

    def delete(self, profile_id: int) -> None:
        if self.get(profile_id) is None:
            raise HTTPException(404, "no such profile")
        self.store.execute("DELETE FROM image_profiles WHERE id = ?", (profile_id,))


def create_profiles_router(store: Store, profiles: Profiles) -> APIRouter:
    router = APIRouter(prefix="/api/images/profiles")
    mutating = [Depends(require_csrf_header)]

    def audit(user: str | None, action: str) -> None:
        store.audit_write(user, "-", "image", action[:200], True, "ok")

    @router.get("")
    async def list_profiles() -> Any:
        return {"profiles": await asyncio.to_thread(profiles.list)}

    @router.post("", dependencies=mutating)
    async def create(request: Request, body: ProfileBody) -> Any:
        user = request.scope.get("pimon.user")
        pid = await asyncio.to_thread(profiles.save, body, user)
        await asyncio.to_thread(audit, user, f"create profile {body.name}")
        return profiles.get(pid)

    @router.put("/{profile_id}", dependencies=mutating)
    async def update(request: Request, profile_id: int, body: ProfileBody) -> Any:
        user = request.scope.get("pimon.user")
        await asyncio.to_thread(profiles.save, body, user, profile_id)
        await asyncio.to_thread(audit, user, f"edit profile {body.name}")
        return profiles.get(profile_id)

    @router.delete("/{profile_id}", dependencies=mutating)
    async def delete(request: Request, profile_id: int) -> Any:
        user = request.scope.get("pimon.user")
        row = profiles.get(profile_id)
        await asyncio.to_thread(profiles.delete, profile_id)
        await asyncio.to_thread(audit, user, f"delete profile {row and row['name']}")
        return {"deleted": profile_id}

    return router
