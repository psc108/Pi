"""The Map page: Kiwix map ZIMs on the fleet's Pis, drawn by the dashboard.

A Kiwix map ZIM (`maps_en_<area>_<date>`) holds OpenStreetMap vector tiles,
the fonts, icons and style to draw them, and a gazetteer of place names. The
Pi's kiwix-serve hands all of that out over plain HTTP on port 8090. The hub
relays it, so the page works through the HTTPS front door (a browser would
block plain-HTTP tiles on an HTTPS page) and only for signed-in users.

The relay is narrow: only nodes whose Kiwix item is installed, only books
that kiwix-serve lists as maps, and only paths inside that book.

The Map page's own layers (markers, postcodes, road features, LoRa nodes)
live on whichever Pi has the Map item: see `pimon.hub.maphost`.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Response

from pimon.hub.control import AgentControl
from pimon.hub.poller import Poller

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
        # The catalogue items installed on each online node, from the same scan;
        # None for one that couldn't be asked. Replaced whole after each scan.
        self.installed: dict[str, set[str] | None] = {}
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

    async def _node_maps(
        self, name: str, installed: dict[str, set[str] | None]
    ) -> list[dict[str, Any]]:
        state = self.poller.nodes.get(name)
        if (
            state is None
            or not state.online
            or not self.control.cfg.control_enabled(state.config)
        ):
            return []
        installed[name] = None
        try:
            status = await self.control.call(state, "GET", "/catalogue")
        except HTTPException:
            return []
        items = (status or {}).get("installed") or {}
        have = {
            k
            for k, v in items.items()
            if isinstance(v, dict) and v.get("state") == "installed"
        }
        installed[name] = have
        if "kiwix" not in have:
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
            installed: dict[str, set[str] | None] = {}
            found = await asyncio.gather(
                *(self._node_maps(n, installed) for n in sorted(self.poller.nodes))
            )
            maps = [m for per_node in found for m in per_node]
            self.installed = installed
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


def create_maps_router(maps: Maps) -> APIRouter:
    """Base maps from kiwix-serve. Registered after the map host's routes, whose
    fixed first segments (markers, mesh, ...) must win over `{node}`."""
    router = APIRouter(prefix="/api/maps")

    @router.get("")
    async def list_maps(refresh: bool = False) -> Any:
        return {"maps": await maps.list(refresh), "port": KIWIX_PORT}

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
