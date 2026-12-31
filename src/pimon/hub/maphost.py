"""The map Pi: where the Map page's layers live, and moving them to another Pi.

The Map catalogue item runs the map service (pimon.mapsvc) on one Pi, the
"map Pi". The hub relays the page's layer calls (`/api/maps/markers`,
`/postcodes/...`, `/roadside/...`, `/mesh/...`) to it through its agent, and
keeps checking roles and writing the audit log as before.

Which Pi: the one the hub last moved the map to, else the only one with the
Map item, else the first by name. A move ("Move the map" on the Map page):

1. the old map Pi snapshots its databases and checksums them and its map ZIM
   files (the ones the new Pi doesn't already have), and stops taking changes;
2. the new Pi's helper pulls every file from the hub with a one-time ticket
   (`/api/maps/handover/blob/...`, no sign-in), the hub streaming each from
   the old Pi's agent, and checks it against the checksum;
3. the hub points the page at the new Pi and the old Pi drops its snapshot.
   The old Pi keeps its copy until its Map item is removed.

Before the Map item, the hub kept these layers itself. That data is the
"hub" source: moved like a Pi's, except that no ZIM files come with it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from pimon.common import read_secret
from pimon.hub.config import HubConfig
from pimon.hub.control import AgentControl, require_csrf_header
from pimon.hub.maps import Maps
from pimon.hub.poller import Poller
from pimon.hub.store import Store
from pimon.mapsvc import ITEM_ID, MAP_ZIM_RE, handover_name_ok
from pimon.mapsvc.handover import Handover, backup_db
from pimon.mapsvc.markers import COLUMNS as MARKER_COLUMNS
from pimon.mapsvc.markers import write_markers_db

log = logging.getLogger("pimon.hub.maphost")

HUB = "hub"
TICKET_HEADER = "x-pimon-map-ticket"
BLOB_PREFIX = "/api/maps/handover/blob/"
SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS map_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
NO_MAP = (
    "no Pi has the Map item: install it on one from the Catalogue to keep "
    "markers, postcodes, road features and LoRa nodes"
)
POLL_S = 2.0
PREPARE_TIMEOUT_S = 3600.0
COPY_TIMEOUT_S = 2 * 24 * 3600.0
_STREAM_TIMEOUT = httpx.Timeout(300.0, connect=10.0)

# What the page may ask the map service for, by method: (path, audit text).
_GET_PATHS = (
    "markers",
    "postcodes",
    "postcodes/within",
    "postcodes/nearest",
    "postcodes/find",
    "roadside",
    "roadside/within",
    "roadside/nearby",
    "mesh",
    "mesh/within",
    "mesh/nearby",
)
_POST_PATHS = {
    "markers": None,  # audited with its label
    "postcodes/update": "fetch postcodes (Code-Point Open)",
    "roadside/update": "fetch road features (OpenStreetMap)",
    "mesh/update": "fetch LoRa networks (public maps)",
}


class MoveBody(BaseModel):
    target: str = Field(min_length=1, max_length=64)


class UseBody(BaseModel):
    node: str = Field(min_length=1, max_length=64)


def _message(exc: HTTPException) -> str:
    d = exc.detail
    if isinstance(d, dict):
        return str(d.get("message") or d.get("code") or d)
    return str(d)


class MapHost:
    def __init__(
        self,
        cfg: HubConfig,
        store: Store,
        poller: Poller,
        control: AgentControl,
        maps: Maps,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.poller = poller
        self.control = control
        self.maps = maps
        self._transport = transport
        store.executescript(SETTINGS_SCHEMA)
        hub_dir = cfg.database.parent
        self.legacy_dir = hub_dir
        self.legacy = Handover(
            hub_dir / "map-handover",
            {
                "markers.db": self._legacy_markers,
                "postcodes.db": lambda out: backup_db(hub_dir / "postcodes.db", out),
                "roadside.db": lambda out: backup_db(hub_dir / "roadside.db", out),
                "mesh.db": lambda out: backup_db(hub_dir / "mesh.db", out),
            },
        )
        self.move: dict[str, Any] = {"status": "idle"}
        self._ticket_digest: str | None = None
        self._task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------ settings

    def _get(self, key: str) -> str | None:
        rows = self.store.query("SELECT value FROM map_settings WHERE key = ?", (key,))
        return str(rows[0][0]) if rows else None

    def _set(self, key: str, value: str | None) -> None:
        if value is None:
            self.store.execute("DELETE FROM map_settings WHERE key = ?", (key,))
        else:
            self.store.execute(
                "INSERT INTO map_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # ------------------------------------------------------------ the map Pi

    async def hosts(self, refresh: bool = False) -> list[str]:
        await self.maps.list(refresh)
        return sorted(
            n for n, ids in self.maps.installed.items() if ids and ITEM_ID in ids
        )

    async def node(self) -> str | None:
        saved = self._get("node")
        state = self.poller.nodes.get(saved) if saved else None
        # An offline map Pi stays the map Pi: its calls say it's unreachable.
        if state is not None and not state.online:
            return saved
        hosts = await self.hosts()
        if saved not in hosts:
            hosts = await self.hosts(refresh=True)
        if saved in hosts:
            return saved
        # Nor is it dropped because its catalogue couldn't be read just now:
        # only once it's known to have lost the Map item, or left the fleet.
        if state is not None and self.maps.installed.get(saved, None) is None:
            return saved
        if not hosts:
            return None
        await asyncio.to_thread(self._set, "node", hosts[0])
        return hosts[0]

    async def relay(
        self,
        request: Request,
        method: str,
        sub: str,
        body: dict[str, Any] | None = None,
    ) -> Any:
        node = await self.node()
        if node is None:
            raise HTTPException(status_code=409, detail=NO_MAP)
        path = "/map/" + sub
        if request.url.query:
            path += "?" + request.url.query
        user = request.scope.get("pimon.user")
        try:
            return await self.control.call(
                self.control.node(node),
                method,
                path,
                body,
                headers={"X-Pimon-User": user} if user else None,
            )
        except HTTPException as exc:
            msg = _message(exc)
            if exc.status_code in (502, 503):
                msg = f"the map Pi ({node}): {msg}"
            raise HTTPException(status_code=exc.status_code, detail=msg) from exc

    # ------------------------------------------------------------ the hub's own data

    def _legacy_markers(self, out: Path) -> bool:
        try:
            rows = self.store.query(
                f"SELECT {', '.join(MARKER_COLUMNS)} FROM map_markers ORDER BY id"
            )
        except sqlite3.OperationalError:  # no such table: never had markers
            return False
        if not rows:
            return False
        write_markers_db(rows, out)
        return True

    def legacy_summary(self) -> dict[str, Any]:
        """What the hub still holds from before the Map item."""
        sizes = {
            n: (self.legacy_dir / n).stat().st_size
            for n in ("postcodes.db", "roadside.db", "mesh.db")
            if (self.legacy_dir / n).is_file()
        }
        try:
            (markers,) = self.store.query("SELECT COUNT(*) FROM map_markers")[0]
        except sqlite3.OperationalError:
            markers = 0
        return {
            "available": bool(sizes or markers) and not self._get("legacy_moved"),
            "moved_to": self._get("legacy_moved"),
            "markers": markers,
            "sizes": sizes,
        }

    # ------------------------------------------------------------ status

    async def status(self) -> dict[str, Any]:
        # The move first: once it reads "success", the node is already the new one.
        move = dict(self.move)
        node = await self.node()
        hosts = await self.hosts()
        info: dict[str, Any] | None = None
        problem = None
        if node is not None:
            try:
                info = await self.control.call(
                    self.control.node(node), "GET", "/map/status"
                )
            except HTTPException as exc:
                problem = _message(exc)
        legacy = await asyncio.to_thread(self.legacy_summary)
        return {
            "node": node,
            "hosts": hosts,
            "info": info,
            "problem": problem,
            "legacy": legacy,
            "move": move,
            "nodes": sorted(n for n, s in self.poller.nodes.items() if s.online),
        }

    async def use(self, node: str) -> None:
        if self._busy():
            raise HTTPException(status_code=409, detail="a map move is running")
        if node not in await self.hosts(refresh=True):
            raise HTTPException(
                status_code=409, detail=f"{node} doesn't have the Map item installed"
            )
        await asyncio.to_thread(self._set, "node", node)

    # ------------------------------------------------------------ moving

    def _busy(self) -> bool:
        return self.move.get("status") in ("preparing", "copying", "finishing")

    def _say(self, msg: str) -> None:
        log.info("map move: %s", msg)
        lines = self.move.setdefault("log", [])
        lines.append(f"{time.strftime('%H:%M:%S')} {msg}")
        del lines[:-100]
        self.move["step"] = msg

    async def start_move(self, target: str, user: str | None) -> dict[str, Any]:
        if self._busy():
            raise HTTPException(status_code=409, detail="a map move is already running")
        state = self.poller.nodes.get(target)
        if state is None:
            raise HTTPException(status_code=404, detail=f"unknown node {target!r}")
        if not state.online:
            raise HTTPException(status_code=409, detail=f"{target} is offline")
        hosts = await self.hosts(refresh=True)
        if target not in hosts:
            raise HTTPException(
                status_code=409,
                detail=f"install the Map item on {target} from the Catalogue first",
            )
        source = await self.node()
        if source == target:
            source = None
        if source is None:
            legacy = await asyncio.to_thread(self.legacy_summary)
            if not legacy["available"]:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"there's no other map to move: {target} is the map Pi"
                        if (await self.node()) == target
                        else "there's no map data to move"
                    ),
                )
            source = HUB
        elif not self.poller.nodes[source].online:
            raise HTTPException(
                status_code=409, detail=f"the map Pi {source} is offline"
            )
        self.move = {
            "status": "preparing",
            "source": source,
            "target": target,
            "user": user,
            "started": time.time(),
            "log": [],
            "error": "",
            "bytes_done": 0,
            "bytes_total": 0,
        }
        self._task = asyncio.create_task(self._run_move(source, target, user))
        return dict(self.move)

    async def cancel_move(self) -> dict[str, Any]:
        if not self._busy() or self._task is None:
            raise HTTPException(status_code=409, detail="no map move is running")
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        return dict(self.move)

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _zims_to_copy(
        self, source: str, target: str
    ) -> tuple[str | None, list[str]]:
        """The source's map ZIM files that the target doesn't already have."""
        if source == HUB:
            return None, []
        src_state = self.control.node(source)
        try:
            src = await self.control.call(src_state, "GET", "/kiwix")
        except HTTPException:
            return None, []  # no Kiwix there: nothing but the databases
        folder = src.get("library_dir")
        files = [
            f for f in src.get("files") or [] if MAP_ZIM_RE.match(f.get("file", ""))
        ]
        if not folder or not files:
            return None, []
        try:
            dst = await self.control.call(self.control.node(target), "GET", "/kiwix")
            have = {(f["file"], f["size"]) for f in dst.get("files") or []}
        except HTTPException as exc:
            raise HTTPException(
                status_code=409,
                detail=f"{source} has map ZIM files to bring: install the Kiwix "
                f"server on {target} first ({_message(exc)})",
            ) from exc
        if not dst.get("installed"):
            raise HTTPException(
                status_code=409,
                detail=f"{source} has map ZIM files to bring: install the Kiwix "
                f"server on {target} first",
            )
        return folder, [f["file"] for f in files if (f["file"], f["size"]) not in have]

    async def _source_call(
        self, source: str, method: str, path: str, body: dict[str, Any] | None = None
    ) -> Any:
        if source == HUB:
            if method == "POST":
                assert body is not None
                return await asyncio.to_thread(
                    self.legacy.start, body["target"], None, []
                )
            if method == "DELETE":
                return await asyncio.to_thread(self.legacy.clear)
            return self.legacy.status()
        return await self.control.call(
            self.control.node(source), method, "/map" + path, body
        )

    async def _run_move(self, source: str, target: str, user: str | None) -> None:
        ticket: str | None = None
        ok = False
        try:
            self._say(f"looking for map ZIM files on {source} that {target} lacks")
            zim_dir, zims = await self._zims_to_copy(source, target)
            self._say(
                f"{source}: snapshotting the map's databases"
                + (f" and checksumming {len(zims)} ZIM file(s)" if zims else "")
            )
            await self._source_call(
                source,
                "POST",
                "/handover",
                {"target": target, "zim_dir": zim_dir, "zims": zims},
            )
            t0 = time.monotonic()
            while True:
                await asyncio.sleep(POLL_S)
                snap = await self._source_call(source, "GET", "/handover")
                if snap.get("status") == "ready":
                    break
                if snap.get("status") != "preparing":
                    raise HTTPException(
                        status_code=502,
                        detail=f"{source} could not prepare the move: "
                        f"{snap.get('error') or snap.get('status')}",
                    )
                self.move["step"] = f"{source}: {snap.get('step') or 'preparing'}"
                if time.monotonic() - t0 > PREPARE_TIMEOUT_S:
                    raise HTTPException(
                        status_code=504, detail="preparing took too long"
                    )
            files = snap.get("files") or []
            if not files:
                raise HTTPException(status_code=409, detail=f"{source} has no map data")
            self.move.update(
                status="copying", files=files, bytes_total=sum(f["size"] for f in files)
            )
            ticket = secrets.token_urlsafe(32)
            self._ticket_digest = hashlib.sha256(ticket.encode()).hexdigest()
            self._say(f"{target}: copying {len(files)} file(s) from {source}")
            await self.control.call(
                self.control.node(target),
                "POST",
                "/mapmove/start",
                {
                    "scheme": "https" if self.cfg.tls_certfile else "http",
                    "port": self.cfg.listen_port,
                    "ticket": ticket,
                    "source": source,
                    "files": [
                        {k: f[k] for k in ("kind", "name", "size", "sha256")}
                        for f in files
                    ],
                },
            )
            t0 = time.monotonic()
            while True:
                await asyncio.sleep(POLL_S)
                st = await self.control.call(
                    self.control.node(target), "GET", "/mapmove"
                )
                job = st.get("job") or {}
                self.move["bytes_done"] = job.get("bytes_done", 0)
                if job.get("step"):
                    self.move["step"] = f"{target}: {job['step']}"
                if job.get("status") == "success":
                    break
                if job.get("status") in ("failed", "stopped"):
                    raise HTTPException(
                        status_code=502,
                        detail=f"{target}: {job.get('error') or job.get('status')}",
                    )
                if time.monotonic() - t0 > COPY_TIMEOUT_S:
                    raise HTTPException(status_code=504, detail="copying took too long")
            self.move["status"] = "finishing"
            await asyncio.to_thread(self._set, "node", target)
            if source == HUB:
                await asyncio.to_thread(self._set, "legacy_moved", target)
            ok = True
            self._say(f"done: the map is on {target}")
            self.move.update(status="success", finished=time.time())
        except asyncio.CancelledError:
            self.move.update(status="stopped", error="stopped", finished=time.time())
            self._say("stopped")
            if self.move.get("files"):
                with contextlib.suppress(HTTPException):
                    await self.control.call(
                        self.control.node(target), "POST", "/mapmove/cancel"
                    )
            raise
        except HTTPException as exc:
            self.move.update(status="failed", error=_message(exc), finished=time.time())
            self._say(f"failed: {_message(exc)}")
        finally:
            self._ticket_digest = None
            with contextlib.suppress(HTTPException, OSError):
                await self._source_call(source, "DELETE", "/handover")
            await asyncio.to_thread(
                self.store.audit_write,
                user,
                target,
                "map",
                f"move the map from {source}",
                ok,
                self.move.get("error") or "ok",
            )

    # ------------------------------------------------------------ the copy itself

    def _check_ticket(self, request: Request, kind: str, name: str) -> dict[str, Any]:
        token = request.headers.get(TICKET_HEADER, "")
        digest = hashlib.sha256(token.encode()).hexdigest()
        if (
            self._ticket_digest is None
            or self.move.get("status") != "copying"
            or not secrets.compare_digest(digest, self._ticket_digest)
        ):
            raise HTTPException(
                status_code=403, detail="no valid ticket for a map move"
            )
        for f in self.move.get("files") or []:
            if f["kind"] == kind and f["name"] == name and handover_name_ok(kind, name):
                return f
        raise HTTPException(status_code=404, detail="not part of this move")

    async def blob(self, request: Request, kind: str, name: str) -> Response:
        self._check_ticket(request, kind, name)
        source = self.move["source"]
        if source == HUB:
            return FileResponse(
                self.legacy.path(kind, name), media_type="application/octet-stream"
            )
        state = self.control.node(source)
        node = state.config
        if state.admin_token is None:
            assert node.admin_token_file is not None
            state.admin_token = await asyncio.to_thread(
                read_secret, node.admin_token_file
            )
        headers = {"Authorization": f"Bearer {state.admin_token}"}
        if "range" in request.headers:
            headers["Range"] = request.headers["range"]
        client = self.poller.client(node)
        req = client.build_request(
            "GET",
            f"/api/v1/map/handover/files/{kind}/{quote(name)}",
            headers=headers,
            timeout=_STREAM_TIMEOUT,
        )
        try:
            resp = await client.send(req, stream=True)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"{source}: {exc}") from exc
        if resp.status_code not in (200, 206):
            await resp.aclose()
            raise HTTPException(
                status_code=502, detail=f"{source} answered HTTP {resp.status_code}"
            )
        keep = ("content-length", "content-range", "accept-ranges")
        # The agent sends files unencoded, so bytes in are bytes out.
        return StreamingResponse(
            resp.aiter_bytes(),
            status_code=resp.status_code,
            media_type="application/octet-stream",
            headers={k: v for k, v in resp.headers.items() if k.lower() in keep},
            background=BackgroundTask(resp.aclose),
        )


def create_maphost_router(host: MapHost) -> APIRouter:
    router = APIRouter(prefix="/api/maps")
    mutating = [Depends(require_csrf_header)]
    store = host.store

    def audit(request: Request, what: str, detail: str, ok: bool = True) -> None:
        store.audit_write(
            request.scope.get("pimon.user"), "-", "map", what[:200], ok, detail
        )

    def get_route(sub: str) -> None:
        async def handler(request: Request) -> Any:
            return await host.relay(request, "GET", sub)

        router.add_api_route(
            "/" + sub, handler, methods=["GET"], name=f"map_get_{sub.replace('/', '_')}"
        )

    for sub in _GET_PATHS:
        get_route(sub)

    @router.get("/mesh/node/{node_id:path}")
    async def mesh_node(request: Request, node_id: str) -> Any:
        if not 1 <= len(node_id) <= 200:
            raise HTTPException(status_code=404, detail="no such node")
        return await host.relay(request, "GET", "mesh/node/" + quote(node_id, safe=""))

    def post_route(sub: str, what: str | None) -> None:
        async def handler(request: Request) -> Any:
            try:
                body = await request.json()
            except ValueError:
                body = None
            if body is not None and not isinstance(body, dict):
                raise HTTPException(status_code=422, detail="expected a JSON object")
            out = await host.relay(request, "POST", sub, body)
            if what is not None:
                area = ""
                if body and all(k in body for k in "swne"):
                    with contextlib.suppress(TypeError, ValueError):
                        area = "area " + ", ".join(
                            f"{float(body[k]):.3f}" for k in "swne"
                        )
                await asyncio.to_thread(audit, request, what, area or "started")
            else:
                # The map service accepted it, so these are a label and numbers.
                b = body or {}
                where = ""
                with contextlib.suppress(KeyError, TypeError, ValueError):
                    where = f"{float(b['lat']):.5f}, {float(b['lon']):.5f}"
                await asyncio.to_thread(
                    audit,
                    request,
                    f"add marker {str(b.get('label', '')).strip()!r}",
                    where,
                )
            return out

        router.add_api_route(
            "/" + sub,
            handler,
            methods=["POST"],
            dependencies=mutating,
            name=f"map_post_{sub.replace('/', '_')}",
        )

    for sub, what in _POST_PATHS.items():
        post_route(sub, what)

    @router.delete("/markers/{marker_id}", dependencies=mutating)
    async def delete_marker(request: Request, marker_id: int) -> Any:
        out = await host.relay(request, "DELETE", f"markers/{marker_id}")
        await asyncio.to_thread(
            audit, request, f"delete marker {out.get('label')!r}", "ok"
        )
        return {"deleted": marker_id}

    # ---- which Pi, and moving it

    @router.get("/host")
    async def host_status() -> Any:
        return await host.status()

    @router.post("/host/use", dependencies=mutating)
    async def host_use(request: Request, body: UseBody) -> Any:
        await host.use(body.node)
        await asyncio.to_thread(audit, request, f"use {body.node} as the map Pi", "ok")
        return await host.status()

    @router.post("/host/move", dependencies=mutating)
    async def host_move(request: Request, body: MoveBody) -> Any:
        return await host.start_move(body.target, request.scope.get("pimon.user"))

    @router.post("/host/move/cancel", dependencies=mutating)
    async def host_move_cancel() -> Any:
        return await host.cancel_move()

    @router.api_route(
        BLOB_PREFIX.removeprefix("/api/maps") + "{kind}/{name}", methods=["GET", "HEAD"]
    )
    async def handover_blob(request: Request, kind: str, name: str) -> Response:
        """For the new map Pi's helper, with the move's ticket: no sign-in (the
        auth middleware lets this path through)."""
        return await host.blob(request, kind, name)

    return router
