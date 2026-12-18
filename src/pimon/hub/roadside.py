"""Road features for the Map page: traffic lights and cameras, from OpenStreetMap.

Kiwix's map tiles leave these out, so an admin fetches them for a map's area
from the public Overpass API, once; the hub keeps them in roadside.db next to
hub.db, so the page works offline afterwards. Fetching another area adds to
what's kept, and fetching an area again replaces what was inside it.

OpenStreetMap is mapped by volunteers: traffic lights are well covered, fixed
speed cameras reasonably, and CCTV and ANPR cameras only where someone has
mapped them. Nothing here is an official list.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException

log = logging.getLogger("pimon.hub.roadside")

# Public Overpass servers, tried in turn: any one of them is often busy or
# down for a while, and some answer an error page with HTTP 200.
OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
ATTRIBUTION = (
    'Road features © <a href="https://www.openstreetmap.org/copyright" '
    'target="_blank">OpenStreetMap</a> contributors (ODbL)'
)
KINDS = ("traffic_signals", "speed_camera", "red_light_camera", "anpr", "cctv")
MAX_AREA_DEG2 = 400.0  # a country; a continent is too much for one query
_MAX_BYTES = 400 << 20
_MAX_POINTS = 6000
_TIMEOUT = httpx.Timeout(900.0, connect=20.0)
_SPEED_ENFORCEMENT = {"maxspeed", "average_speed"}
# Tags worth keeping for the details panel; the rest is mapping bookkeeping.
_KEEP_TAGS = {
    "maxspeed", "direction", "camera:direction", "camera:type", "camera:mount",
    "surveillance", "surveillance:type", "surveillance:zone", "operator", "ref",
    "name", "description", "note", "traffic_signals", "traffic_signals:sound",
    "traffic_signals:vibration", "crossing", "button_operated", "enforcement",
    "height", "highway", "man_made", "check_date", "survey:date", "average_speed",
    "also",
}  # fmt: skip


def query(s: float, w: float, n: float, e: float) -> str:
    return (
        f"[out:json][timeout:800][maxsize:536870912][bbox:{s},{w},{n},{e}];"
        "(node[highway=traffic_signals];node[highway=speed_camera];"
        "node[man_made=surveillance];)->.n;.n out qt;"
        'rel[enforcement~"^(maxspeed|traffic_signals|average_speed)$"]->.r;'
        '.r out qt;node(r.r:"device")->.d;.d out qt;'
    )


def _surveillance_kind(tags: dict[str, str]) -> str | None:
    types = {t.strip() for t in tags.get("surveillance:type", "camera").split(";")}
    if "ALPR" in types:
        return "anpr"
    if "camera" in types:
        return "cctv"
    return None  # guards, gunshot detectors and other sensors


def classify(
    elements: list[dict[str, Any]],
) -> list[tuple[str, str, float, float, str]]:
    """Overpass elements -> (osm id, kind, lat, lon, tags as JSON)."""
    nodes: dict[int, dict[str, Any]] = {}
    for el in elements:
        if el.get("type") == "node" and "lat" in el and "lon" in el:
            nodes[el["id"]] = el
    # Enforcement relations point at the camera ("device"); they also carry
    # the limit, and say which cameras watch red lights.
    red: set[int] = set()
    speed: dict[int, dict[str, str]] = {}
    for el in elements:
        if el.get("type") != "relation":
            continue
        tags = el.get("tags") or {}
        what = tags.get("enforcement", "")
        for m in el.get("members") or []:
            if m.get("type") != "node" or m.get("role") != "device":
                continue
            if what == "traffic_signals":
                red.add(m["ref"])
            elif what in _SPEED_ENFORCEMENT:
                extra = {"enforcement": what}
                if tags.get("maxspeed"):
                    extra["maxspeed"] = tags["maxspeed"]
                speed[m["ref"]] = extra

    out = []
    for node_id, el in nodes.items():
        tags = dict(el.get("tags") or {})
        if node_id in speed:
            for k, v in speed[node_id].items():
                tags.setdefault(k, v)
        is_speed = tags.get("highway") == "speed_camera" or node_id in speed
        if node_id in red:
            kind = "red_light_camera"
            if is_speed:
                tags["also"] = "speed camera"
        elif is_speed:
            kind = "speed_camera"
        elif tags.get("highway") == "traffic_signals":
            kind = "traffic_signals"
        elif tags.get("man_made") == "surveillance":
            kind = _surveillance_kind(tags) or ""
        else:
            kind = ""
        if not kind:
            continue
        kept = {k: str(v)[:200] for k, v in tags.items() if k in _KEEP_TAGS}
        out.append((f"n{node_id}", kind, float(el["lat"]), float(el["lon"]),
                    json.dumps(kept, ensure_ascii=False)))  # fmt: skip
    return out


SCHEMA = """
CREATE TABLE IF NOT EXISTS feature (
    id   TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    lat  REAL NOT NULL,
    lon  REAL NOT NULL,
    tags TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS feature_where ON feature (kind, lat, lon);
CREATE TABLE IF NOT EXISTS area (
    s REAL NOT NULL, w REAL NOT NULL, n REAL NOT NULL, e REAL NOT NULL,
    fetched REAL NOT NULL, osm_base TEXT NOT NULL, counts TEXT NOT NULL,
    PRIMARY KEY (s, w, n, e)
);
"""


def store(
    path: Path, bbox: tuple[float, float, float, float], payload: dict[str, Any]
) -> dict[str, int]:
    """Replace what's kept inside bbox with this Overpass answer."""
    rows = classify(payload.get("elements") or [])
    counts = {k: 0 for k in KINDS}
    for r in rows:
        counts[r[1]] += 1
    s, w, n, e = bbox
    osm_base = str((payload.get("osm3s") or {}).get("timestamp_osm_base", ""))[:40]
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.executescript(SCHEMA)
            conn.execute(
                "DELETE FROM feature WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                (s, n, w, e),
            )
            conn.executemany(
                "INSERT OR REPLACE INTO feature VALUES (?, ?, ?, ?, ?)", rows
            )
            conn.execute(
                "INSERT OR REPLACE INTO area VALUES (?, ?, ?, ?, ?, ?, ?)",
                (s, w, n, e, time.time(), osm_base, json.dumps(counts)),
            )
    finally:
        conn.close()
    return counts


def _metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(h)))


class Roadside:
    def __init__(
        self, path: Path, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.path = path
        self._transport = transport
        self.updating = False
        self.step = ""
        self.error = ""
        self._task: asyncio.Task[None] | None = None

    def _connect(self) -> sqlite3.Connection:
        if not self.path.exists():
            raise HTTPException(
                status_code=404,
                detail="road features aren't on the hub: an admin can fetch them "
                "on the Map page",
            )
        return sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)

    def status(self) -> dict[str, Any]:
        areas: list[dict[str, Any]] = []
        totals = {k: 0 for k in KINDS}
        if self.path.exists():
            try:
                with contextlib.closing(self._connect()) as c:
                    for s, w, n, e, fetched, base, counts in c.execute(
                        "SELECT s, w, n, e, fetched, osm_base, counts FROM area "
                        "ORDER BY fetched"
                    ):
                        areas.append(
                            {
                                "bbox": [w, s, e, n],
                                "fetched": fetched,
                                "osm_base": base,
                                "counts": json.loads(counts),
                            }
                        )
                    for kind, count in c.execute(
                        "SELECT kind, COUNT(*) FROM feature GROUP BY kind"
                    ):
                        totals[kind] = count
            except sqlite3.Error as exc:
                log.warning("roadside file %s: %s", self.path, exc)
        return {
            "loaded": bool(areas),
            "areas": areas,
            "totals": totals,
            "updating": self.updating,
            "step": self.step,
            "error": self.error,
            "attribution": ATTRIBUTION,
        }

    def within(
        self, kinds: list[str], s: float, w: float, n: float, e: float
    ) -> dict[str, Any]:
        if not kinds:
            return {"features": [], "more": False}
        marks = ",".join("?" * len(kinds))
        with contextlib.closing(self._connect()) as c:
            rows = c.execute(
                f"SELECT id, kind, lat, lon, tags FROM feature WHERE kind IN ({marks}) "
                "AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? LIMIT ?",
                (*kinds, s, n, w, e, _MAX_POINTS + 1),
            ).fetchall()
        return {
            "features": [
                {"id": i, "kind": k, "lat": la, "lon": lo, "tags": json.loads(t)}
                for i, k, la, lo, t in rows[:_MAX_POINTS]
            ],
            "more": len(rows) > _MAX_POINTS,
        }

    def nearby(
        self, lat: float, lon: float, metres: float = 300
    ) -> list[dict[str, Any]]:
        """The nearest of each kind within `metres`, nearest first."""
        dlat = metres / 111_000
        dlon = metres / (111_000 * max(0.1, math.cos(math.radians(lat))))
        with contextlib.closing(self._connect()) as c:
            rows = c.execute(
                "SELECT id, kind, lat, lon, tags FROM feature WHERE "
                "lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                (lat - dlat, lat + dlat, lon - dlon, lon + dlon),
            ).fetchall()
        best: dict[str, dict[str, Any]] = {}
        for i, k, la, lo, t in rows:
            d = _metres(lat, lon, la, lo)
            if d <= metres and (k not in best or d < best[k]["metres"]):
                best[k] = {"id": i, "kind": k, "lat": la, "lon": lo,
                           "tags": json.loads(t), "metres": d}  # fmt: skip
        return sorted(best.values(), key=lambda f: f["metres"])

    # ---- fetching from Overpass

    def start_update(self, bbox: tuple[float, float, float, float]) -> None:
        s, w, n, e = bbox
        if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
            raise HTTPException(status_code=422, detail="not an area")
        if (n - s) * (e - w) > MAX_AREA_DEG2:
            raise HTTPException(
                status_code=422,
                detail="that map's area is too big to fetch in one go "
                "(a country is fine; a continent isn't)",
            )
        if self.updating:
            raise HTTPException(status_code=409, detail="already fetching")
        self.updating = True
        self.error = ""
        self.step = "asking OpenStreetMap (Overpass); a country takes a few minutes"
        self._task = asyncio.create_task(self._update(bbox))

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _ask(
        self,
        client: httpx.AsyncClient,
        url: str,
        bbox: tuple[float, float, float, float],
    ) -> dict[str, Any]:
        """One server's answer, or ValueError saying why it isn't usable."""
        host = httpx.URL(url).host
        self.step = f"asking OpenStreetMap ({host}); a country takes a few minutes"
        async with client.stream("POST", url, data={"data": query(*bbox)}) as resp:
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            if "json" not in resp.headers.get("content-type", ""):
                # Overpass reports runtime errors as an HTML page, even with 200.
                raise ValueError("answered with an error page, not data")
            chunks = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > _MAX_BYTES:
                    raise ValueError("the answer is unexpectedly large")
                chunks.append(chunk)
                self.step = f"downloading from {host}: {size / 1e6:.0f} MB"
        try:
            payload = json.loads(b"".join(chunks))
        except json.JSONDecodeError as exc:
            raise ValueError("the answer was cut short") from exc
        if not isinstance(payload, dict) or "elements" not in payload:
            raise ValueError("the answer isn't the expected JSON")
        remark = str(payload.get("remark") or "")
        if "error" in remark.lower() or "timed out" in remark.lower():
            raise ValueError(remark[:200])
        return payload

    async def _update(self, bbox: tuple[float, float, float, float]) -> None:
        tried: list[str] = []
        try:
            payload = None
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=_TIMEOUT,
                headers={"User-Agent": "pimon-map/1"},
            ) as client:
                for url in OVERPASS_URLS:
                    try:
                        payload = await self._ask(client, url, bbox)
                        break
                    except (httpx.HTTPError, ValueError) as exc:
                        reason = str(exc) or type(exc).__name__
                        log.warning("roadside: %s: %s", url, reason)
                        tried.append(f"{httpx.URL(url).host}: {reason}")
            if payload is None:
                raise ValueError(
                    "no OpenStreetMap (Overpass) server could answer just now; "
                    "they're public and often busy, so try again later ("
                    + "; ".join(tried)
                    + ")"
                )
            self.step = "saving"
            counts = await asyncio.to_thread(store, self.path, bbox, payload)
            log.info("roadside: %s for %s", counts, bbox)
            self.step = ""
        except (ValueError, sqlite3.Error, OSError) as exc:
            log.warning("roadside: fetch failed: %s", exc)
            self.error = str(exc)
            self.step = ""
        finally:
            self.updating = False
