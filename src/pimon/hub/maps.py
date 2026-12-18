"""The Map page: Kiwix map ZIMs on the fleet's Pis, drawn by the dashboard.

A Kiwix map ZIM (`maps_en_<area>_<date>`) holds OpenStreetMap vector tiles,
the fonts, icons and style to draw them, and a gazetteer of place names. The
Pi's kiwix-serve hands all of that out over plain HTTP on port 8090. The hub
relays it, so the page works through the HTTPS front door (a browser would
block plain-HTTP tiles on an HTTPS page) and only for signed-in users.

The relay is narrow: only nodes whose Kiwix item is installed, only books
that kiwix-serve lists as maps, and only paths inside that book.

Markers people drop on the map are kept on the hub, for everyone to see.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field, field_validator

from pimon.hub.control import AgentControl, require_csrf_header
from pimon.hub.mesh import NETS, Mesh
from pimon.hub.poller import Poller
from pimon.hub.postcodes import LEVELS, Postcodes
from pimon.hub.roadside import KINDS, Roadside
from pimon.hub.store import Store

log = logging.getLogger("pimon.hub.maps")

KIWIX_PORT = 8090
LIST_TTL_S = 60.0
REFRESH_MIN_S = 10.0
_TIMEOUT = httpx.Timeout(15.0, connect=4.0)
_MAX_FEED = 4 << 20
_MAX_ITEM = 16 << 20
_MAX_PAGE = 256 << 10

# kiwix-serve names a book after its file: maps_en_united-kingdom_2026-06.
BOOK = re.compile(r"^maps_[A-Za-z0-9][A-Za-z0-9._-]{0,150}$")
# Paths inside a map ZIM: tiles/14/8186/5448.pbf, fonts/Noto Sans Bold/0-255.pbf,
# sprites/ofm_f384/ofm@2x.png, assets/kiwix-dark, planet, content/config.json.
_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9 ._@,()+-]{0,120}"
CONTENT_PATH = re.compile(rf"^{_SEGMENT}(/{_SEGMENT}){{0,6}}$")
# What a gazetteer page points at: ../index.html#lat=52.18894&lon=0.05843&zoom=12
_PLACE_LINK = re.compile(
    r"#lat=(-?\d{1,2}(?:\.\d+)?)&(?:amp;)?lon=(-?\d{1,3}(?:\.\d+)?)"
    r"&(?:amp;)?zoom=(\d{1,2})"
)
_DISAMBIG_ITEM = re.compile(
    r'<a href="[^"]*?(#lat=[^"]+)"[^>]*class="place-item"[^>]*>.*?'
    r'class="place-label">([^<]{1,200})<',
    re.S,
)
_TITLE = re.compile(r"<title>([^<]{1,200})</title>")
_ATOM = "{http://www.w3.org/2005/Atom}"
# Pass these on from kiwix-serve; everything else is dropped.
_KEEP_HEADERS = ("content-type", "etag", "last-modified")


def check_book(book: str) -> str:
    if not BOOK.match(book):
        raise HTTPException(status_code=404, detail="not a map")
    return book


def check_path(path: str) -> str:
    # Every segment starts with a letter or digit, so "." and ".." can't pass.
    if not CONTENT_PATH.match(path):
        raise HTTPException(status_code=404, detail="not a map file")
    return path


def parse_maps(feed: bytes) -> list[dict[str, Any]]:
    """The map books in a kiwix-serve OPDS feed (catalog/v2/entries)."""
    root = ET.fromstring(feed)
    out = []
    for entry in root.iter(f"{_ATOM}entry"):
        book = None
        for link in entry.iter(f"{_ATOM}link"):
            href = link.get("href", "")
            if link.get("type") == "text/html" and href.startswith("/content/"):
                book = href.removeprefix("/content/").strip("/")
        if not book or not BOOK.match(book):
            continue
        updated = (entry.findtext(f"{_ATOM}updated") or "")[:10]
        out.append(
            {
                "book": book,
                "title": (entry.findtext(f"{_ATOM}title") or book).strip()[:200],
                "summary": (entry.findtext(f"{_ATOM}summary") or "").strip()[:300],
                "date": updated,
            }
        )
    return sorted(out, key=lambda m: m["title"])


def parse_place(page: str, fallback: str) -> list[dict[str, Any]]:
    """Places a gazetteer page points at: one for a place, several for a
    disambiguation page."""
    items = _DISAMBIG_ITEM.findall(page)
    if items:
        found = [(html.unescape(label).strip(), frag) for frag, label in items]
    else:
        title = _TITLE.search(page)
        label = html.unescape(title.group(1)).strip() if title else fallback
        found = [(label, page)]
    out = []
    for label, text in found:
        m = _PLACE_LINK.search(text)
        if not m:
            continue
        lat, lon, zoom = float(m.group(1)), float(m.group(2)), int(m.group(3))
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            out.append({"label": label, "lat": lat, "lon": lon, "zoom": zoom})
    return out


class Maps:
    def __init__(
        self,
        poller: Poller,
        control: AgentControl,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.poller = poller
        self.control = control
        self._client = httpx.AsyncClient(
            transport=transport, timeout=_TIMEOUT, follow_redirects=False
        )
        self._cached: tuple[float, list[dict[str, Any]]] | None = None
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        await self._client.aclose()

    def _base(self, node: str) -> str:
        state = self.poller.nodes.get(node)
        host = urlsplit(state.config.url).hostname if state else None
        if not host:
            raise HTTPException(status_code=404, detail=f"unknown node {node!r}")
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host}:{KIWIX_PORT}"

    async def _node_maps(self, name: str) -> list[dict[str, Any]]:
        state = self.poller.nodes.get(name)
        if (
            state is None
            or not state.online
            or not self.control.cfg.control_enabled(state.config)
        ):
            return []
        try:
            status = await self.control.call(state, "GET", "/catalogue")
        except HTTPException:
            return []
        kiwix = ((status or {}).get("installed") or {}).get("kiwix") or {}
        if kiwix.get("state") != "installed":
            return []
        try:
            resp = await self._client.get(
                f"{self._base(name)}/catalog/v2/entries", params={"count": "-1"}
            )
            resp.raise_for_status()
            if len(resp.content) > _MAX_FEED:
                raise ValueError("the Kiwix catalogue is unexpectedly large")
            maps = await asyncio.to_thread(parse_maps, resp.content)
        except (httpx.HTTPError, ValueError, ET.ParseError) as exc:
            log.warning("kiwix maps on %s: %s", name, exc)
            return []
        return [{"node": name, **m} for m in maps]

    async def list(self, refresh: bool = False) -> list[dict[str, Any]]:
        async with self._lock:
            # A refresh asks every Pi again, so not more than every few seconds.
            age = time.monotonic() - self._cached[0] if self._cached else None
            if (
                self._cached
                and age is not None
                and age < (REFRESH_MIN_S if refresh else LIST_TTL_S)
            ):
                return self._cached[1]
            found = await asyncio.gather(
                *(self._node_maps(n) for n in sorted(self.poller.nodes))
            )
            maps = [m for per_node in found for m in per_node]
            self._cached = (time.monotonic(), maps)
            return maps

    async def _check(self, node: str, book: str) -> str:
        check_book(book)
        for refresh in (False, True):
            maps = await self.list(refresh)
            if any(m["node"] == node and m["book"] == book for m in maps):
                return self._base(node)
        raise HTTPException(status_code=404, detail=f"no map {book!r} on {node!r}")

    async def fetch(self, node: str, book: str, path: str) -> Response:
        base = await self._check(node, book)
        check_path(path)
        url = f"{base}/content/{quote(book)}/{quote(path)}"
        try:
            resp = await self._client.get(url)
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502, detail=f"kiwix-serve on {node}: {type(exc).__name__}"
            ) from exc
        if resp.status_code != 200:
            # kiwix-serve answers missing tiles (empty sea) with 404: pass it on.
            raise HTTPException(status_code=404 if resp.status_code == 404 else 502)
        if len(resp.content) > _MAX_ITEM:
            raise HTTPException(status_code=502, detail="map file unexpectedly large")
        headers = {k: v for k, v in resp.headers.items() if k.lower() in _KEEP_HEADERS}
        # The book's name carries its date, so what it holds never changes.
        headers["Cache-Control"] = "private, max-age=604800, immutable"
        return Response(content=resp.content, headers=headers)

    async def search(self, node: str, book: str, term: str) -> list[dict[str, Any]]:
        base = await self._check(node, book)
        try:
            resp = await self._client.get(
                f"{base}/suggest", params={"content": book, "term": term, "count": "10"}
            )
            resp.raise_for_status()
            suggestions = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail=f"kiwix-serve on {node}: {type(exc).__name__}"
            ) from exc
        paths = [
            s["path"]
            for s in suggestions
            if isinstance(s, dict)
            and s.get("kind") == "path"
            and isinstance(s.get("path"), str)
            and s["path"].startswith("search/")
            and CONTENT_PATH.match(s["path"])
        ][:10]

        async def one(path: str) -> list[dict[str, Any]]:
            try:
                page = await self._client.get(
                    f"{base}/content/{quote(book)}/{quote(path)}"
                )
            except httpx.HTTPError:
                return []
            if page.status_code != 200 or len(page.content) > _MAX_PAGE:
                return []
            return parse_place(page.text, path.removeprefix("search/"))

        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for places in await asyncio.gather(*(one(p) for p in paths)):
            for place in places:
                if place["label"] not in seen:
                    seen.add(place["label"])
                    out.append(place)
        return out[:20]


MARKERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS map_markers (
    id          INTEGER PRIMARY KEY,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    label       TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    created     REAL NOT NULL,
    created_by  TEXT
);
"""
MAX_MARKERS = 2000


class MarkerBody(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    label: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=1000)

    @field_validator("label", "note")
    @classmethod
    def _plain(cls, v: str) -> str:
        v = v.strip()
        if any(ord(c) < 32 and c not in "\n\t" for c in v):
            raise ValueError("no control characters")
        return v


class Markers:
    def __init__(self, store: Store) -> None:
        self.store = store
        store.executescript(MARKERS_SCHEMA)

    def list(self) -> list[dict[str, Any]]:
        rows = self.store.query(
            "SELECT id, lat, lon, label, note, created, created_by FROM map_markers "
            "ORDER BY id"
        )
        keys = ("id", "lat", "lon", "label", "note", "created", "created_by")
        return [dict(zip(keys, r, strict=True)) for r in rows]

    def add(self, body: MarkerBody, user: str | None) -> int:
        (count,) = self.store.query("SELECT COUNT(*) FROM map_markers")[0]
        if count >= MAX_MARKERS:
            raise HTTPException(
                status_code=409, detail=f"there are already {MAX_MARKERS} markers"
            )
        new_id = self.store.execute(
            "INSERT INTO map_markers (lat, lon, label, note, created, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (body.lat, body.lon, body.label, body.note, time.time(), user),
        )
        assert new_id is not None
        return new_id

    def delete(self, marker_id: int) -> str:
        rows = self.store.query(
            "SELECT label FROM map_markers WHERE id = ?", (marker_id,)
        )
        if not rows:
            raise HTTPException(status_code=404, detail="no such marker")
        self.store.execute("DELETE FROM map_markers WHERE id = ?", (marker_id,))
        return str(rows[0][0])


class AreaBody(BaseModel):
    s: float = Field(ge=-90, le=90)
    w: float = Field(ge=-180, le=180)
    n: float = Field(ge=-90, le=90)
    e: float = Field(ge=-180, le=180)


def create_maps_router(
    store: Store,
    maps: Maps,
    markers: Markers,
    postcodes: Postcodes,
    roadside: Roadside,
    mesh: Mesh,
) -> APIRouter:
    router = APIRouter(prefix="/api/maps")
    mutating = [Depends(require_csrf_header)]

    # ---- road features (OpenStreetMap, on the hub)

    @router.get("/roadside")
    async def roadside_status() -> Any:
        return await asyncio.to_thread(roadside.status)

    @router.get("/roadside/within")
    async def roadside_within(
        kinds: str,
        s: float = Query(ge=-90, le=90),
        w: float = Query(ge=-180, le=180),
        n: float = Query(ge=-90, le=90),
        e: float = Query(ge=-180, le=180),
    ) -> Any:
        wanted = [k for k in kinds.split(",") if k]
        if any(k not in KINDS for k in wanted):
            raise HTTPException(status_code=422, detail=f"kinds are {list(KINDS)}")
        return await asyncio.to_thread(roadside.within, wanted, s, w, n, e)

    @router.get("/roadside/nearby")
    async def roadside_nearby(
        lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)
    ) -> Any:
        return {"nearby": await asyncio.to_thread(roadside.nearby, lat, lon)}

    @router.post("/roadside/update", dependencies=mutating)
    async def roadside_update(request: Request, body: AreaBody) -> Any:
        bbox = (body.s, body.w, body.n, body.e)
        roadside.start_update(bbox)
        store.audit_write(
            request.scope.get("pimon.user"), "-", "map",
            "fetch road features (OpenStreetMap)", True,
            "area " + ", ".join(f"{v:.3f}" for v in bbox),
        )  # fmt: skip
        return {"started": True}

    # ---- LoRa networks (public maps, on the hub)

    @router.get("/mesh")
    async def mesh_status() -> Any:
        return await asyncio.to_thread(mesh.status)

    @router.get("/mesh/within")
    async def mesh_within(
        nets: str,
        s: float = Query(ge=-90, le=90),
        w: float = Query(ge=-180, le=180),
        n: float = Query(ge=-90, le=90),
        e: float = Query(ge=-180, le=180),
        days: float | None = Query(default=None, gt=0, le=3650),
    ) -> Any:
        wanted = [k for k in nets.split(",") if k]
        if any(k not in NETS for k in wanted):
            raise HTTPException(status_code=422, detail=f"nets are {list(NETS)}")
        since = time.time() - days * 86400 if days else None
        return await asyncio.to_thread(mesh.within, wanted, s, w, n, e, since)

    @router.get("/mesh/node/{node_id}")
    async def mesh_node(node_id: str = Path(max_length=200)) -> Any:
        got = await asyncio.to_thread(mesh.node, node_id)
        if got is None:
            raise HTTPException(status_code=404, detail="no such node")
        return got

    @router.get("/mesh/nearby")
    async def mesh_nearby(
        nets: str,
        lat: float = Query(ge=-90, le=90),
        lon: float = Query(ge=-180, le=180),
        days: float | None = Query(default=None, gt=0, le=3650),
    ) -> Any:
        wanted = [k for k in nets.split(",") if k]
        if any(k not in NETS for k in wanted):
            raise HTTPException(status_code=422, detail=f"nets are {list(NETS)}")
        since = time.time() - days * 86400 if days else None
        return {"nearby": await asyncio.to_thread(mesh.nearby, lat, lon, wanted, since)}

    @router.post("/mesh/update", dependencies=mutating)
    async def mesh_update(request: Request, body: AreaBody) -> Any:
        bbox = (body.s, body.w, body.n, body.e)
        mesh.start_update(bbox)
        store.audit_write(
            request.scope.get("pimon.user"), "-", "map",
            "fetch LoRa networks (public maps)", True,
            "area " + ", ".join(f"{v:.3f}" for v in bbox),
        )  # fmt: skip
        return {"started": True}

    # ---- postcodes (Code-Point Open, on the hub)

    @router.get("/postcodes")
    async def postcode_status() -> Any:
        return await asyncio.to_thread(postcodes.status)

    @router.get("/postcodes/within")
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

    @router.get("/postcodes/nearest")
    async def postcode_nearest(
        e: float = Query(ge=0, le=700000), n: float = Query(ge=0, le=1300000)
    ) -> Any:
        return {"nearest": await asyncio.to_thread(postcodes.nearest, e, n)}

    @router.get("/postcodes/find")
    async def postcode_find(q: str = Query(min_length=1, max_length=12)) -> Any:
        return {"found": await asyncio.to_thread(postcodes.find, q)}

    @router.post("/postcodes/update", dependencies=mutating)
    async def postcode_update(request: Request) -> Any:
        postcodes.start_update()
        store.audit_write(
            request.scope.get("pimon.user"), "-", "map",
            "fetch postcodes (Code-Point Open)", True, "started",
        )  # fmt: skip
        return {"started": True}

    @router.get("")
    async def list_maps(refresh: bool = False) -> Any:
        return {"maps": await maps.list(refresh), "port": KIWIX_PORT}

    @router.get("/markers")
    async def list_markers() -> Any:
        return {"markers": await asyncio.to_thread(markers.list)}

    @router.post("/markers", dependencies=mutating)
    async def add_marker(request: Request, body: MarkerBody) -> Any:
        user = request.scope.get("pimon.user")
        try:
            new_id = await asyncio.to_thread(markers.add, body, user)
        except sqlite3.Error as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        store.audit_write(
            user, "-", "map", f"add marker {body.label!r}"[:200], True,
            f"{body.lat:.5f}, {body.lon:.5f}",
        )  # fmt: skip
        return {"id": new_id}

    @router.delete("/markers/{marker_id}", dependencies=mutating)
    async def delete_marker(request: Request, marker_id: int) -> Any:
        user = request.scope.get("pimon.user")
        label = await asyncio.to_thread(markers.delete, marker_id)
        store.audit_write(
            user, "-", "map", f"delete marker {label!r}"[:200], True, "ok"
        )
        return {"deleted": marker_id}

    @router.get("/{node}/{book}/search")
    async def search(node: str, book: str, q: str) -> Any:
        term = q.strip()
        if not 1 <= len(term) <= 100:
            raise HTTPException(status_code=422, detail="search for 1-100 characters")
        return {"places": await maps.search(node, book, term)}

    @router.get("/{node}/{book}/c/{path:path}")
    async def content(node: str, book: str, path: str) -> Response:
        return await maps.fetch(node, book, path)

    return router
