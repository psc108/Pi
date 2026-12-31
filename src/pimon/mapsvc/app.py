"""The map service's HTTP API, served on its unix socket for the agent to relay.

Paths are the Map page's own (`/api/maps/<path>` on the hub is `/<path>`
here). The caller is always this Pi's agent, which has already checked the
hub's admin token; the hub checks the user's role and writes the audit log,
and names the user in X-Pimon-User for the markers they add.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path as FsPath
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from pimon import __version__
from pimon.mapsvc import DB_FILES, HANDOVER_DIRNAME
from pimon.mapsvc.handover import MAX_ZIMS, Handover, backup_db
from pimon.mapsvc.markers import MarkerBody, Markers
from pimon.mapsvc.mesh import NETS, Mesh
from pimon.mapsvc.postcodes import LEVELS, Postcodes
from pimon.mapsvc.roadside import KINDS, Roadside

log = logging.getLogger("pimon.mapsvc")

USER_HEADER = "x-pimon-user"


class AreaBody(BaseModel):
    s: float = Field(ge=-90, le=90)
    w: float = Field(ge=-180, le=180)
    n: float = Field(ge=-90, le=90)
    e: float = Field(ge=-180, le=180)


class HandoverBody(BaseModel):
    target: str = Field(min_length=1, max_length=64)
    zim_dir: str | None = Field(default=None, max_length=255)
    zims: list[str] = Field(default_factory=list, max_length=MAX_ZIMS)


def _user(request: Request) -> str | None:
    user = request.headers.get(USER_HEADER, "").strip()
    return user[:200] or None


def _wanted(raw: str, allowed: dict[str, Any], what: str) -> list[str]:
    wanted = [k for k in raw.split(",") if k]
    if any(k not in allowed for k in wanted):
        raise HTTPException(status_code=422, detail=f"{what} are {list(allowed)}")
    return wanted


def create_map_app(
    data_dir: FsPath, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    markers = Markers(data_dir / "markers.db")
    postcodes = Postcodes(data_dir / "postcodes.db", transport=transport)
    roadside = Roadside(data_dir / "roadside.db", transport=transport)
    mesh = Mesh(data_dir / "mesh.db", transport=transport)
    handover = Handover(
        data_dir / HANDOVER_DIRNAME,
        {
            name: (lambda out, src=data_dir / name: backup_db(src, out))
            for name in DB_FILES
        },
    )

    def fetching() -> str | None:
        for what, layer in (
            ("postcodes", postcodes),
            ("road features", roadside),
            ("LoRa networks", mesh),
        ):
            if layer.updating:
                return what
        return None

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # A snapshot left from before a restart is no use: the hub starts again.
        await asyncio.to_thread(handover.clear)
        yield
        for layer in (postcodes, roadside, mesh):
            await layer.stop()
        await asyncio.to_thread(handover.clear)

    app = FastAPI(
        title="pimon map service",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/status")
    async def status() -> Any:
        def gather() -> dict[str, Any]:
            return {
                "version": __version__,
                "markers": markers.count(),
                "postcodes": postcodes.status(),
                "roadside": roadside.status(),
                "mesh": mesh.status(),
                "handover": handover.status(),
                "sizes": {
                    n: (data_dir / n).stat().st_size
                    for n in DB_FILES
                    if (data_dir / n).is_file()
                },
            }

        return await asyncio.to_thread(gather)

    # ---- road features

    @app.get("/roadside")
    async def roadside_status() -> Any:
        return await asyncio.to_thread(roadside.status)

    @app.get("/roadside/within")
    async def roadside_within(
        kinds: str,
        s: float = Query(ge=-90, le=90),
        w: float = Query(ge=-180, le=180),
        n: float = Query(ge=-90, le=90),
        e: float = Query(ge=-180, le=180),
    ) -> Any:
        wanted = _wanted(kinds, KINDS, "kinds")
        return await asyncio.to_thread(roadside.within, wanted, s, w, n, e)

    @app.get("/roadside/nearby")
    async def roadside_nearby(
        lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)
    ) -> Any:
        return {"nearby": await asyncio.to_thread(roadside.nearby, lat, lon)}

    @app.post("/roadside/update")
    async def roadside_update(body: AreaBody) -> Any:
        handover.refuse_if_moving()
        roadside.start_update((body.s, body.w, body.n, body.e))
        return {"started": True}

    # ---- LoRa networks

    @app.get("/mesh")
    async def mesh_status() -> Any:
        return await asyncio.to_thread(mesh.status)

    @app.get("/mesh/within")
    async def mesh_within(
        nets: str,
        s: float = Query(ge=-90, le=90),
        w: float = Query(ge=-180, le=180),
        n: float = Query(ge=-90, le=90),
        e: float = Query(ge=-180, le=180),
        days: float | None = Query(default=None, gt=0, le=3650),
    ) -> Any:
        wanted = _wanted(nets, NETS, "nets")
        since = time.time() - days * 86400 if days else None
        return await asyncio.to_thread(mesh.within, wanted, s, w, n, e, since)

    @app.get("/mesh/node/{node_id:path}")
    async def mesh_node(node_id: str = Path(max_length=200)) -> Any:
        got = await asyncio.to_thread(mesh.node, node_id)
        if got is None:
            raise HTTPException(status_code=404, detail="no such node")
        return got

    @app.get("/mesh/nearby")
    async def mesh_nearby(
        nets: str,
        lat: float = Query(ge=-90, le=90),
        lon: float = Query(ge=-180, le=180),
        days: float | None = Query(default=None, gt=0, le=3650),
    ) -> Any:
        wanted = _wanted(nets, NETS, "nets")
        since = time.time() - days * 86400 if days else None
        return {"nearby": await asyncio.to_thread(mesh.nearby, lat, lon, wanted, since)}

    @app.post("/mesh/update")
    async def mesh_update(body: AreaBody) -> Any:
        handover.refuse_if_moving()
        mesh.start_update((body.s, body.w, body.n, body.e))
        return {"started": True}

    # ---- postcodes

    @app.get("/postcodes")
    async def postcode_status() -> Any:
        return await asyncio.to_thread(postcodes.status)

    @app.get("/postcodes/within")
    async def postcodes_within(
        level: str,
        e1: float = Query(ge=-1e6, le=2e6),
        n1: float = Query(ge=-1e6, le=2e6),
        e2: float = Query(ge=-1e6, le=2e6),
        n2: float = Query(ge=-1e6, le=2e6),
    ) -> Any:
        if level not in LEVELS:
            raise HTTPException(
                status_code=422, detail=f"level is one of {list(LEVELS)}"
            )
        return await asyncio.to_thread(postcodes.within, LEVELS[level], e1, n1, e2, n2)

    @app.get("/postcodes/nearest")
    async def postcode_nearest(
        e: float = Query(ge=0, le=700000), n: float = Query(ge=0, le=1300000)
    ) -> Any:
        return {"nearest": await asyncio.to_thread(postcodes.nearest, e, n)}

    @app.get("/postcodes/find")
    async def postcode_find(q: str = Query(min_length=1, max_length=12)) -> Any:
        return {"found": await asyncio.to_thread(postcodes.find, q)}

    @app.post("/postcodes/update")
    async def postcode_update() -> Any:
        handover.refuse_if_moving()
        postcodes.start_update()
        return {"started": True}

    # ---- markers

    @app.get("/markers")
    async def list_markers() -> Any:
        return {"markers": await asyncio.to_thread(markers.list)}

    @app.post("/markers")
    async def add_marker(request: Request, body: MarkerBody) -> Any:
        handover.refuse_if_moving()
        return {"id": await asyncio.to_thread(markers.add, body, _user(request))}

    @app.delete("/markers/{marker_id}")
    async def delete_marker(marker_id: int) -> Any:
        handover.refuse_if_moving()
        label = await asyncio.to_thread(markers.delete, marker_id)
        return {"deleted": marker_id, "label": label}

    # ---- moving the map to another Pi

    @app.get("/handover")
    async def handover_status() -> Any:
        return handover.status()

    @app.post("/handover")
    async def handover_start(body: HandoverBody) -> Any:
        busy = fetching()
        if busy:
            raise HTTPException(
                status_code=409, detail=f"fetching {busy}; move the map once it's done"
            )
        return await asyncio.to_thread(
            handover.start, body.target, body.zim_dir, body.zims
        )

    @app.delete("/handover")
    async def handover_clear() -> Any:
        return await asyncio.to_thread(handover.clear)

    @app.get("/handover/files/{kind}/{name}")
    async def handover_file(kind: str, name: str) -> FileResponse:
        return FileResponse(
            handover.path(kind, name), media_type="application/octet-stream"
        )

    app.state.handover = handover
    return app
