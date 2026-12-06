"""Groups, join codes and Pis that joined through them.

Nodes come from two places: hub.yaml (static, edited by hand) and the hub
database (Pis that ran ``install.sh --join`` with a code from the dashboard).
Both kinds can be put in a group; groups are ordered, and that order is the
order cluster-wide updates go in, one group after another.

Joining is the one hub endpoint without dashboard login: a new Pi has no
credentials, only the join code. Codes are random, stored hashed, expire, and
have a use count; a failing client is rate-limited. The hub only accepts a Pi
it can reach back at the address the request came from, with the tokens it
was given, so a code alone cannot point the hub at some other host.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import logging
import os
import re
import secrets
import socket
import sqlite3
import ssl
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from pimon.hub.config import HubConfig, NodeConfig
from pimon.hub.control import require_csrf_header
from pimon.hub.poller import Poller
from pimon.hub.store import Store

log = logging.getLogger("pimon.hub.cluster")

GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,31}$")
NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
CODE_PREFIX = "pmj-"
MAX_FAILURES = 10  # bad join attempts per client ...
FAILURE_WINDOW_S = 600.0  # ... in this window, then 429
JOIN_VERIFY_TIMEOUT_S = 8.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    name     TEXT PRIMARY KEY,
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memberships (
    node TEXT PRIMARY KEY,
    grp  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS joined_nodes (
    name       TEXT PRIMARY KEY,
    url        TEXT NOT NULL,
    verify_tls INTEGER NOT NULL DEFAULT 1,
    joined_at  REAL NOT NULL,
    code_id    INTEGER
);
CREATE TABLE IF NOT EXISTS join_codes (
    id         INTEGER PRIMARY KEY,
    digest     TEXT UNIQUE NOT NULL,
    grp        TEXT,
    uses_left  INTEGER NOT NULL,
    used       INTEGER NOT NULL DEFAULT 0,
    expires    REAL NOT NULL,
    created    REAL NOT NULL,
    created_by TEXT,
    revoked    INTEGER NOT NULL DEFAULT 0,
    assess     INTEGER NOT NULL DEFAULT 1
);
"""


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class Registry:
    """Database side of groups, joined nodes and join codes."""

    def __init__(self, store: Store, tokens_dir: Path) -> None:
        self.store = store
        self.tokens_dir = tokens_dir
        store.executescript(SCHEMA)
        # Databases from before join codes could queue an assessment.
        with contextlib.suppress(sqlite3.OperationalError):
            store.execute(
                "ALTER TABLE join_codes ADD COLUMN assess INTEGER NOT NULL DEFAULT 1"
            )

    # ---- groups

    def groups(self) -> list[str]:
        rows = self.store.query("SELECT name FROM groups ORDER BY position, name")
        return [r[0] for r in rows]

    def memberships(self) -> dict[str, str]:
        return dict(self.store.query("SELECT node, grp FROM memberships"))

    def group_of(self, node: str) -> str | None:
        rows = self.store.query("SELECT grp FROM memberships WHERE node = ?", (node,))
        return rows[0][0] if rows else None

    def add_group(self, name: str) -> None:
        if not GROUP_RE.match(name):
            raise HTTPException(
                422, "group name: 1-32 letters, digits, spaces, '.', '_' or '-'"
            )
        if name in self.groups():
            raise HTTPException(409, f"group {name!r} already exists")
        self.store.execute(
            "INSERT INTO groups (name, position) "
            "VALUES (?, COALESCE((SELECT MAX(position) FROM groups), 0) + 1)",
            (name,),
        )

    def delete_group(self, name: str) -> None:
        self._require_group(name)
        self.store.execute("DELETE FROM memberships WHERE grp = ?", (name,))
        self.store.execute("DELETE FROM groups WHERE name = ?", (name,))

    def reorder(self, names: list[str]) -> None:
        if sorted(names) != sorted(self.groups()):
            raise HTTPException(422, "the new order must list every group once")
        for pos, name in enumerate(names, 1):
            self.store.execute(
                "UPDATE groups SET position = ? WHERE name = ?", (pos, name)
            )

    def assign(self, node: str, group: str | None) -> None:
        if group is None:
            self.store.execute("DELETE FROM memberships WHERE node = ?", (node,))
            return
        self._require_group(group)
        self.store.execute(
            "INSERT OR REPLACE INTO memberships (node, grp) VALUES (?, ?)",
            (node, group),
        )

    def _require_group(self, name: str) -> None:
        if name not in self.groups():
            raise HTTPException(404, f"no group {name!r}")

    # ---- joined nodes

    def token_paths(self, name: str) -> tuple[Path, Path]:
        return (
            self.tokens_dir / f"{name}.token",
            self.tokens_dir / f"{name}.admin.token",
        )

    def joined(self) -> list[NodeConfig]:
        rows = self.store.query(
            "SELECT name, url, verify_tls FROM joined_nodes ORDER BY joined_at"
        )
        out = []
        for name, url, verify in rows:
            token, admin = self.token_paths(name)
            out.append(
                NodeConfig(
                    name=name,
                    url=url,
                    token_file=token,
                    admin_token_file=admin if admin.exists() else None,
                    verify_tls=bool(verify),
                )
            )
        return out

    def save_joined(
        self, node: NodeConfig, token: str, admin: str | None, code_id: int
    ) -> None:
        self.tokens_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        token_path, admin_path = self.token_paths(node.name)
        _write_secret(token_path, token)
        if admin:
            _write_secret(admin_path, admin)
        else:
            admin_path.unlink(missing_ok=True)
        self.store.execute(
            "INSERT OR REPLACE INTO joined_nodes "
            "(name, url, verify_tls, joined_at, code_id) VALUES (?, ?, ?, ?, ?)",
            (node.name, node.url, int(node.verify_tls), time.time(), code_id),
        )

    def forget(self, name: str) -> None:
        self.store.execute("DELETE FROM joined_nodes WHERE name = ?", (name,))
        self.store.execute("DELETE FROM memberships WHERE node = ?", (name,))
        for path in self.token_paths(name):
            path.unlink(missing_ok=True)

    # ---- join codes

    def new_code(
        self,
        group: str | None,
        uses: int,
        ttl_s: float,
        user: str | None,
        assess: bool = True,
    ) -> dict[str, Any]:
        if group is not None:
            self._require_group(group)
        code = CODE_PREFIX + secrets.token_urlsafe(18)
        now = time.time()
        code_id = self.store.execute(
            "INSERT INTO join_codes (digest, grp, uses_left, expires, created, "
            "created_by, assess) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (_digest(code), group, uses, now + ttl_s, now, user, int(assess)),
        )
        return {
            "id": code_id,
            "code": code,
            "group": group,
            "expires": now + ttl_s,
            "assess": assess,
        }

    def codes(self) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT id, grp, uses_left, used, expires, created, created_by, assess "
            "FROM join_codes WHERE revoked = 0 AND uses_left > 0 AND expires > ? "
            "ORDER BY id DESC",
            (time.time(),),
        )
        keys = ("id", "group", "uses_left", "used", "expires", "created",
                "created_by", "assess")  # fmt: skip
        return [dict(zip(keys, r, strict=True)) | {"assess": bool(r[7])} for r in rows]

    def code_assesses(self, code_id: int) -> bool:
        rows = self.store.query(
            "SELECT assess FROM join_codes WHERE id = ?", (code_id,)
        )
        return bool(rows and rows[0][0])

    def revoke(self, code_id: int) -> None:
        self.store.execute("UPDATE join_codes SET revoked = 1 WHERE id = ?", (code_id,))

    def check_code(self, code: str) -> tuple[int, str | None]:
        """The code's id and group, if it can still be used."""
        rows = self.store.query(
            "SELECT id, grp FROM join_codes WHERE digest = ? AND revoked = 0 "
            "AND uses_left > 0 AND expires > ?",
            (_digest(code), time.time()),
        )
        if not rows:
            raise HTTPException(403, "join code is not valid (wrong, used or expired)")
        return rows[0][0], rows[0][1]

    def use_code(self, code_id: int) -> None:
        self.store.execute(
            "UPDATE join_codes SET uses_left = uses_left - 1, used = used + 1 "
            "WHERE id = ?",
            (code_id,),
        )


def _write_secret(path: Path, value: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value + "\n")
    tmp.replace(path)


# ---------------------------------------------------------------- API


class GroupBody(BaseModel):
    name: str = Field(max_length=32)


class OrderBody(BaseModel):
    names: list[str] = Field(max_length=100)


class MembershipBody(BaseModel):
    group: str | None = Field(default=None, max_length=32)


class CodeBody(BaseModel):
    group: str | None = Field(default=None, max_length=32)
    uses: int = Field(default=1, ge=1, le=50)
    ttl_hours: float = Field(default=24, gt=0, le=168)
    # Stress-test each Pi that joins with this code, to record what it can do.
    assess: bool = True


class JoinBody(BaseModel):
    code: str = Field(min_length=8, max_length=64)
    name: str = Field(max_length=63)
    port: int = Field(default=9101, ge=1, le=65535)
    scheme: str = Field(default="http", pattern=r"^https?$")
    # Optional DNS name for the agent URL (needed for TLS); it must resolve to
    # the address the join request comes from.
    host: str | None = Field(default=None, max_length=253)
    token: str = Field(min_length=32, max_length=256)
    admin_token: str | None = Field(default=None, min_length=32, max_length=256)


class _FailureLimiter:
    def __init__(self) -> None:
        self.failures: dict[str, deque[float]] = defaultdict(deque)

    def check(self, client: str) -> None:
        q = self.failures[client]
        while q and q[0] < time.monotonic() - FAILURE_WINDOW_S:
            q.popleft()
        if len(q) >= MAX_FAILURES:
            raise HTTPException(429, "too many failed join attempts; wait 10 minutes")

    def fail(self, client: str) -> None:
        self.failures[client].append(time.monotonic())


async def _resolves_to(host: str, addr: str) -> bool:
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except OSError:
        return False
    want = ipaddress.ip_address(addr)
    return any(ipaddress.ip_address(i[4][0]) == want for i in infos)


def create_cluster_router(
    cfg: HubConfig,
    poller: Poller,
    store: Store,
    registry: Registry,
    assessments: Any = None,
) -> APIRouter:
    router = APIRouter(prefix="/api")
    limiter = _FailureLimiter()
    static = {n.name for n in cfg.nodes}

    def manage(request: Request) -> str | None:
        """Every cluster change needs dashboard login and the CSRF header."""
        require_csrf_header(request)
        if not cfg.login_configured:
            raise HTTPException(
                403,
                "set 'auth' or 'proxy_auth' in hub.yaml to manage groups and add Pis",
            )
        return request.scope.get("pimon.user")

    def audit(user: str | None, node: str, action: str, ok: bool, msg: str) -> None:
        store.audit_write(user, node, "cluster", action, ok, msg)

    @router.get("/cluster")
    def overview(request: Request) -> dict[str, Any]:
        members = registry.memberships()
        joined = {n.name for n in registry.joined()}
        return {
            # Only admins change groups or add Pis (the hub enforces it).
            "manageable": request.scope.get("pimon.role") == "admin",
            "groups": registry.groups(),
            "nodes": [
                {
                    "name": name,
                    "group": members.get(name),
                    "source": "joined" if name in joined else "hub.yaml",
                    "online": state.online,
                    "url": state.config.url,
                    "control": cfg.control_enabled(state.config),
                }
                for name, state in poller.nodes.items()
            ],
            "codes": registry.codes(),
        }

    @router.post("/cluster/groups")
    def add_group(body: GroupBody, user: str | None = Depends(manage)) -> dict:
        registry.add_group(body.name.strip())
        audit(user, "-", f"add group {body.name.strip()}", True, "ok")
        return {"groups": registry.groups()}

    @router.delete("/cluster/groups/{group}")
    def delete_group(group: str, user: str | None = Depends(manage)) -> dict:
        registry.delete_group(group)
        audit(user, "-", f"delete group {group}", True, "members now ungrouped")
        return {"groups": registry.groups()}

    @router.put("/cluster/groups")
    def reorder(body: OrderBody, user: str | None = Depends(manage)) -> dict:
        registry.reorder(body.names)
        audit(user, "-", "reorder groups", True, " > ".join(body.names))
        return {"groups": registry.groups()}

    @router.put("/cluster/nodes/{node}/group")
    def assign(
        node: str, body: MembershipBody, user: str | None = Depends(manage)
    ) -> dict:
        if node not in poller.nodes:
            raise HTTPException(404, f"unknown node {node!r}")
        registry.assign(node, body.group)
        audit(user, node, f"group -> {body.group or 'none'}", True, "ok")
        return {"node": node, "group": body.group}

    @router.delete("/cluster/nodes/{node}")
    async def remove(node: str, user: str | None = Depends(manage)) -> dict:
        if node in static:
            raise HTTPException(
                409, f"{node} is in hub.yaml: remove it there and restart pimon-hub"
            )
        if node not in poller.nodes:
            raise HTTPException(404, f"unknown node {node!r}")
        await poller.remove_node(node)
        registry.forget(node)
        audit(user, node, "remove", True, "tokens deleted; agent left installed")
        return {"removed": node}

    @router.post("/cluster/join-codes")
    def new_code(
        body: CodeBody, request: Request, user: str | None = Depends(manage)
    ) -> dict:
        out = registry.new_code(
            body.group, body.uses, body.ttl_hours * 3600, user, body.assess
        )
        out["command"] = _join_command(cfg, request, out["code"])
        audit(
            user,
            "-",
            f"join code #{out['id']}",
            True,
            f"group {body.group or 'none'}, {body.uses} use(s), "
            f"{body.ttl_hours:g} h" + (", assess on join" if body.assess else ""),
        )
        return out

    @router.delete("/cluster/join-codes/{code_id}")
    def revoke(code_id: int, user: str | None = Depends(manage)) -> dict:
        registry.revoke(code_id)
        audit(user, "-", f"revoke join code #{code_id}", True, "ok")
        return {"revoked": code_id}

    @router.post("/join")
    async def join(body: JoinBody, request: Request) -> dict[str, Any]:
        """Called by install.sh on a new Pi. Open: the join code is the
        credential. Not usable unless the hub has dashboard login."""
        # Behind the front door this is the real client, not the proxy.
        client = request.scope.get("pimon.client") or "unknown"
        limiter.check(client)
        try:
            if not cfg.login_configured:
                raise HTTPException(403, "this hub has no dashboard login: no joins")
            code_id, group = registry.check_code(body.code)
            if not NODE_RE.match(body.name):
                raise HTTPException(422, "name must be 1-63 chars of [A-Za-z0-9_.-]")
            if body.name in static:
                raise HTTPException(
                    409, f"{body.name} is already in hub.yaml on the hub"
                )
            host = client
            if body.host:
                if not await _resolves_to(body.host, client):
                    raise HTTPException(
                        422, f"{body.host} does not resolve to {client}"
                    )
                host = body.host
            elif ":" in host:
                host = f"[{host}]"
            url = f"{body.scheme}://{host}:{body.port}"
            await _verify_agent(poller, url, body.token, body.admin_token)
        except HTTPException as exc:
            limiter.fail(client)
            log.warning("join from %s as %s refused: %s", client, body.name, exc.detail)
            await asyncio.to_thread(
                audit, None, body.name, "join", False, f"from {client}: {exc.detail}"
            )
            raise

        node = NodeConfig(
            name=body.name,
            url=url,
            token_file=registry.token_paths(body.name)[0],
            admin_token_file=(
                registry.token_paths(body.name)[1] if body.admin_token else None
            ),
        )
        rejoin = body.name in poller.nodes
        if rejoin:
            await poller.remove_node(body.name)
        registry.save_joined(node, body.token, body.admin_token, code_id)
        registry.use_code(code_id)
        if group is not None and group in registry.groups():
            registry.assign(body.name, group)
        poller.add_node(node)
        assess = (
            assessments is not None
            and cfg.control_enabled(node)
            and await asyncio.to_thread(registry.code_assesses, code_id)
        )
        if assess:
            await asyncio.to_thread(
                assessments.request,
                body.name,
                "re-joined the cluster" if rejoin else "joined the cluster",
                None,
            )
        msg = f"{url}, group {group or 'none'} (code #{code_id})"
        if assess:
            msg += "; assessment queued"
        log.info("%s %s: %s", "re-joined" if rejoin else "joined", body.name, msg)
        await asyncio.to_thread(
            audit, None, body.name, "rejoin" if rejoin else "join", True, msg
        )
        return {
            "name": body.name,
            "url": url,
            "group": group,
            "control": cfg.control_enabled(node),
            "rejoined": rejoin,
            "assessment_queued": assess,
        }

    return router


HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$")


def ca_fingerprint(ca_file: Path | None) -> str | None:
    """SHA-256 of the cluster root CA certificate (DER), lower-case hex."""
    if ca_file is None:
        return None
    try:
        der = ssl.PEM_cert_to_DER_cert(ca_file.read_text())
    except (OSError, ValueError) as exc:
        log.warning("ca_file %s: %s", ca_file, exc)
        return None
    return hashlib.sha256(der).hexdigest()


def join_target(cfg: HubConfig, request: Request) -> tuple[str, str | None]:
    """The hub URL a new Pi joins through, and the CA fingerprint to pin.

    hub.yaml's join_url wins. Otherwise the way the admin reached the hub:
    behind the front door that is https on its public name (NGINX talks plain
    http to the hub, so base_url would say http), with the root CA pinned by
    fingerprint because the new Pi doesn't trust it yet."""
    if cfg.join_url:
        url = cfg.join_url.rstrip("/")
        return url, ca_fingerprint(cfg.ca_file) if url.startswith("https") else None
    hub = str(request.base_url).rstrip("/")
    host = request.headers.get("host", "")
    if request.scope.get("pimon.via") == "proxy" and HOST_RE.match(host):
        return f"https://{host}", ca_fingerprint(cfg.ca_file)
    return hub, None


def _join_command(cfg: HubConfig, request: Request, code: str) -> str:
    """The install.sh line for a new Pi."""
    hub, fp = join_target(cfg, request)
    extra = f" --ca-fingerprint {fp}" if fp else ""
    return f"sudo ./deploy/install.sh --join {hub} --code {code}{extra}"


async def _verify_agent(
    poller: Poller, url: str, token: str, admin_token: str | None
) -> None:
    """The hub must be able to reach the new agent with the tokens it was sent:
    proves the request came from that Pi, and that its firewall lets us in."""
    async with httpx.AsyncClient(
        base_url=url, timeout=JOIN_VERIFY_TIMEOUT_S, transport=poller.transport
    ) as client:
        try:
            r = await client.get(
                "/api/v1/info", headers={"Authorization": f"Bearer {token}"}
            )
            if r.status_code != 200:
                raise HTTPException(
                    422, f"the agent at {url} rejected its token (HTTP {r.status_code})"
                )
            if admin_token:
                r = await client.get(
                    "/api/v1/os", headers={"Authorization": f"Bearer {admin_token}"}
                )
                if r.status_code in (401, 403, 404):
                    raise HTTPException(
                        422,
                        f"the agent at {url} has no working control API "
                        f"(HTTP {r.status_code}); was --enable-control applied?",
                    )
        except httpx.HTTPError as exc:
            raise HTTPException(
                422,
                f"the hub cannot reach the agent at {url} ({type(exc).__name__}); "
                "is port 9101 open to the hub in this Pi's firewall?",
            ) from exc
