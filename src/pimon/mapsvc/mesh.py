"""LoRa networks for the Map page: Meshtastic, MeshCore and LoRaWAN gateways.

Public maps of these networks are fetched by an admin for a map's area and
kept by the map service on the map Pi (mesh.db), so the page works offline:

* Meshtastic nodes, from two maps fed by Meshtastic's public MQTT server:
  meshtastic.liamcottle.net (which also has who hears whom) and meshmap.net.
  They see different nodes, so both are merged by node number.
* MeshCore nodes (companions, repeaters, room servers, sensors), from
  map.meshcore.io.
* LoRaWAN gateways on The Things Network and the networks it peers with,
  from Packet Broker's public mapper.

Only nodes whose owners publish them appear, and many round their position;
it is a snapshot, so each node keeps when it was last heard.

Every node has a `source`. These are all "public"; a Meshtastic radio on a
Pi (not built yet) will add nodes it hears itself as "radio:<pi>", into the
same table and the same layer, without touching the public ones.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException

log = logging.getLogger("pimon.mapsvc.mesh")

NETS = ("meshtastic", "meshcore", "lorawan")
LIAM_URL = "https://meshtastic.liamcottle.net/api/v1/nodes"
MESHMAP_URL = "https://meshmap.net/nodes.json"
MESHCORE_URL = "https://map.meshcore.io/api/v1/nodes"
TTN_URL = "https://mapper.packetbroker.net/api/v2/gateways"
SOURCES = {
    "liamcottle": ("meshtastic", "meshtastic.liamcottle.net"),
    "meshmap": ("meshtastic", "meshmap.net"),
    "meshcore": ("meshcore", "map.meshcore.io"),
    "packetbroker": ("lorawan", "mapper.packetbroker.net"),
}
ATTRIBUTION = (
    "LoRa: Meshtastic nodes via meshtastic.liamcottle.net and meshmap.net; "
    "MeshCore via map.meshcore.io; LoRaWAN gateways via Packet Broker"
)
MAX_AREA_DEG2 = 400.0
_MAX_BYTES = 200 << 20
_MAX_POINTS = 6000
_TIMEOUT = httpx.Timeout(300.0, connect=20.0)
MESHCORE_TYPES = {1: "Companion", 2: "Repeater", 3: "Room server", 4: "Sensor"}


def _ts(text: Any) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _inside(lat: Any, lon: Any, bbox: tuple[float, float, float, float]) -> bool:
    s, w, n, e = bbox
    return (
        isinstance(lat, int | float)
        and isinstance(lon, int | float)
        and (lat, lon) != (0, 0)
        and s <= lat <= n
        and w <= lon <= e
    )


def precision_m(bits: Any) -> int | None:
    """Meshtastic position precision (bits kept) as the size of the cell the
    node is somewhere in; None when it's exact. 13 bits is about 2.9 km."""
    if not isinstance(bits, int) or bits <= 0 or bits >= 32:
        return None
    return round(2914 * 2 ** (13 - bits))


def _clean(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


Row = tuple[str, str, str, float, float, str, float | None, str, str]


def meshtastic_rows(
    liam: dict[str, Any] | None,
    meshmap: dict[str, Any] | None,
    bbox: tuple[float, float, float, float],
) -> list[Row]:
    """Both Meshtastic maps, merged by node number, inside bbox."""
    nodes: dict[str, dict[str, Any]] = {}
    for n in (liam or {}).get("nodes") or []:
        if not isinstance(n, dict) or n.get("latitude") is None:
            continue
        lat, lon = n["latitude"] / 1e7, n["longitude"] / 1e7
        if not _inside(lat, lon, bbox):
            continue
        num = str(n.get("node_id"))
        nodes[num] = {
            "lat": lat, "lon": lon,
            "name": n.get("long_name") or n.get("short_name") or num,
            "heard": _ts(n.get("updated_at")),
            "via": ["meshtastic.liamcottle.net"],
            "info": _clean({
                "short": n.get("short_name"), "hex": n.get("node_id_hex"),
                "role": n.get("role_name"), "hardware": n.get("hardware_model_name"),
                "firmware": n.get("firmware_version"), "region": n.get("region_name"),
                "preset": n.get("modem_preset_name"), "altitude": n.get("altitude"),
                "battery": n.get("battery_level"), "voltage": n.get("voltage"),
                "precision_m": precision_m(n.get("position_precision")),
                "position_at": _ts(n.get("position_updated_at")),
            }),
            "links": [
                {"to": f"mt:{x['node_id']}", "snr": x.get("snr")}
                for x in n.get("neighbours") or []
                if isinstance(x, dict) and x.get("node_id") is not None
            ],
        }  # fmt: skip
    for num, n in (meshmap or {}).items():
        if not isinstance(n, dict) or n.get("latitude") is None:
            continue
        lat, lon = n["latitude"] / 1e7, n["longitude"] / 1e7
        heard = max((v for v in (n.get("seenBy") or {}).values()
                     if isinstance(v, int | float)), default=None)  # fmt: skip
        info = _clean({
            "short": n.get("shortName"), "hex": f"!{int(num):08x}",
            "role": n.get("role"), "hardware": n.get("hwModel"),
            "firmware": n.get("fwVersion"), "region": n.get("region"),
            "preset": n.get("modemPreset"), "altitude": n.get("altitude"),
            "battery": n.get("batteryLevel"), "voltage": n.get("voltage"),
            "precision_m": precision_m(n.get("precision")),
        }) if str(num).isdigit() else {}  # fmt: skip
        have = nodes.get(str(num))
        if have:
            have["via"].append("meshmap.net")
            for k, v in info.items():
                have["info"].setdefault(k, v)
            if heard and (have["heard"] or 0) < heard:
                have["heard"] = heard
            continue
        if not str(num).isdigit() or not _inside(lat, lon, bbox):
            continue
        nodes[str(num)] = {
            "lat": lat, "lon": lon,
            "name": n.get("longName") or info.get("short") or num,
            "heard": heard, "via": ["meshmap.net"], "info": info, "links": [],
        }  # fmt: skip
    rows = []
    for num, n in nodes.items():
        info = {**n["info"], "via": n["via"]}
        if n["links"]:
            info["links"] = n["links"]
        rows.append((f"mt:{num}", "meshtastic", "public", n["lat"], n["lon"],
                     str(n["name"])[:80], n["heard"],
                     json.dumps(info, ensure_ascii=False), ""))  # fmt: skip
    return rows


def meshcore_rows(data: Any, bbox: tuple[float, float, float, float]) -> list[Row]:
    rows = []
    for n in data if isinstance(data, list) else []:
        if not isinstance(n, dict) or not _inside(
            n.get("adv_lat"), n.get("adv_lon"), bbox
        ):
            continue
        key = str(n.get("public_key", ""))[:64]
        if not key:
            continue
        params = n.get("params") if isinstance(n.get("params"), dict) else {}
        info = _clean({
            "type": MESHCORE_TYPES.get(n.get("type"), f"type {n.get('type')}"),
            "key": key[:16], "freq": params.get("freq"), "bw": params.get("bw"),
            "sf": params.get("sf"), "cr": params.get("cr"),
            "via": ["map.meshcore.io"],
        })  # fmt: skip
        rows.append((f"mc:{key}", "meshcore", "public", float(n["adv_lat"]),
                     float(n["adv_lon"]), str(n.get("adv_name") or key[:8])[:80],
                     _ts(n.get("last_advert")) or _ts(n.get("updated_date")),
                     json.dumps(info, ensure_ascii=False), ""))  # fmt: skip
    return rows


def lorawan_rows(data: Any, bbox: tuple[float, float, float, float]) -> list[Row]:
    rows = []
    for g in data if isinstance(data, list) else []:
        loc = g.get("location") if isinstance(g, dict) else None
        if not isinstance(loc, dict) or not _inside(
            loc.get("latitude"), loc.get("longitude"), bbox
        ):
            continue
        gid = f"{g.get('netID', '')}/{g.get('tenantID', '')}/{g.get('id', '')}"[:120]
        info = _clean({
            "network": g.get("tenantID"), "net_id": g.get("netID"),
            "online": bool(g.get("online")), "eui": g.get("eui"),
            "cluster": g.get("clusterID"), "altitude": loc.get("altitude") or None,
            "antennas": g.get("antennaCount"), "placement": g.get("antennaPlacement"),
            "via": ["Packet Broker"],
        })  # fmt: skip
        rows.append((f"gw:{gid}", "lorawan", "public", float(loc["latitude"]),
                     float(loc["longitude"]), str(g.get("id", ""))[:80],
                     _ts(g.get("updatedAt")), json.dumps(info, ensure_ascii=False),
                     "online" if g.get("online") else "offline"))  # fmt: skip
    return rows


SCHEMA = """
CREATE TABLE IF NOT EXISTS node (
    id     TEXT PRIMARY KEY,
    net    TEXT NOT NULL,
    source TEXT NOT NULL,
    lat    REAL NOT NULL,
    lon    REAL NOT NULL,
    name   TEXT NOT NULL,
    heard  REAL,
    info   TEXT NOT NULL,
    state  TEXT NOT NULL DEFAULT ''
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS node_where ON node (net, lat, lon);
CREATE TABLE IF NOT EXISTS fetch (
    source TEXT NOT NULL,
    s REAL NOT NULL, w REAL NOT NULL, n REAL NOT NULL, e REAL NOT NULL,
    fetched REAL NOT NULL, count INTEGER NOT NULL,
    PRIMARY KEY (source, s, w, n, e)
);
"""


def store(
    path: Path,
    bbox: tuple[float, float, float, float],
    net: str,
    source_name: str,
    rows: list[Row],
) -> None:
    """Replace one network's public nodes inside bbox."""
    s, w, n, e = bbox
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.executescript(SCHEMA)
            conn.execute(
                "DELETE FROM node WHERE net = ? AND source = 'public' "
                "AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                (net, s, n, w, e),
            )
            conn.executemany(
                "INSERT OR REPLACE INTO node VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
            )
            conn.execute(
                "INSERT OR REPLACE INTO fetch VALUES (?, ?, ?, ?, ?, ?, ?)",
                (source_name, s, w, n, e, time.time(), len(rows)),
            )
    finally:
        conn.close()


def _metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371008.8 * math.asin(min(1.0, math.sqrt(h)))


class Mesh:
    def __init__(
        self, path: Path, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.path = path
        self._transport = transport
        self.updating = False
        self.step = ""
        self.errors: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None

    def _connect(self) -> sqlite3.Connection:
        if not self.path.exists():
            raise HTTPException(
                status_code=404,
                detail="LoRa networks aren't on the map Pi: an admin can fetch them "
                "on the Map page",
            )
        return sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)

    def status(self) -> dict[str, Any]:
        fetches: list[dict[str, Any]] = []
        totals = {k: 0 for k in NETS}
        if self.path.exists():
            try:
                with contextlib.closing(self._connect()) as c:
                    for src, s, w, n, e, fetched, count in c.execute(
                        "SELECT source, s, w, n, e, fetched, count FROM fetch "
                        "ORDER BY fetched"
                    ):
                        fetches.append(
                            {"source": src, "bbox": [w, s, e, n],
                             "fetched": fetched, "count": count}
                        )  # fmt: skip
                    for net, count in c.execute(
                        "SELECT net, COUNT(*) FROM node GROUP BY net"
                    ):
                        totals[net] = count
            except sqlite3.Error as exc:
                log.warning("mesh file %s: %s", self.path, exc)
        return {
            "loaded": bool(fetches),
            "fetches": fetches,
            "totals": totals,
            "sources": {k: v[1] for k, v in SOURCES.items()},
            "updating": self.updating,
            "step": self.step,
            "errors": self.errors,
            "attribution": ATTRIBUTION,
        }

    def within(
        self,
        nets: list[str],
        s: float,
        w: float,
        n: float,
        e: float,
        since: float | None,
    ) -> dict[str, Any]:
        if not nets:
            return {"nodes": [], "more": False}
        marks = ",".join("?" * len(nets))
        # Online gateways show whenever they were last updated.
        sql = (
            f"SELECT id, net, source, lat, lon, name, heard, info, state FROM node "
            f"WHERE net IN ({marks}) AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?"
        )
        args: list[Any] = [*nets, s, n, w, e]
        if since is not None:
            sql += " AND (heard >= ? OR state = 'online')"
            args.append(since)
        sql += " LIMIT ?"
        args.append(_MAX_POINTS + 1)
        with contextlib.closing(self._connect()) as c:
            rows = c.execute(sql, args).fetchall()
        keys = ("id", "net", "source", "lat", "lon", "name", "heard", "info", "state")
        out = []
        for r in rows[:_MAX_POINTS]:
            d = dict(zip(keys, r, strict=True))
            d["info"] = json.loads(d["info"])
            out.append(d)
        return {"nodes": out, "more": len(rows) > _MAX_POINTS}

    def node(self, node_id: str) -> dict[str, Any] | None:
        with contextlib.closing(self._connect()) as c:
            r = c.execute(
                "SELECT id, net, source, lat, lon, name, heard, info, state FROM node "
                "WHERE id = ?",
                (node_id,),
            ).fetchone()
        if r is None:
            return None
        keys = ("id", "net", "source", "lat", "lon", "name", "heard", "info", "state")
        d = dict(zip(keys, r, strict=True))
        d["info"] = json.loads(d["info"])
        return d

    def nearby(
        self,
        lat: float,
        lon: float,
        nets: list[str],
        since: float | None = None,
        metres: float = 5000,
    ) -> list[dict[str, Any]]:
        """The nearest node of each network within `metres`."""
        if not nets:
            return []
        dlat = metres / 111_000
        dlon = metres / (111_000 * max(0.1, math.cos(math.radians(lat))))
        marks = ",".join("?" * len(nets))
        sql = (
            f"SELECT id, net, lat, lon, name, heard FROM node WHERE net IN ({marks}) "
            "AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?"
        )
        args: list[Any] = [*nets, lat - dlat, lat + dlat, lon - dlon, lon + dlon]
        if since is not None:
            sql += " AND (heard >= ? OR state = 'online')"
            args.append(since)
        with contextlib.closing(self._connect()) as c:
            rows = c.execute(sql, args).fetchall()
        best: dict[str, dict[str, Any]] = {}
        for i, net, la, lo, name, heard in rows:
            d = _metres(lat, lon, la, lo)
            if d <= metres and (net not in best or d < best[net]["metres"]):
                best[net] = {"id": i, "net": net, "lat": la, "lon": lo,
                             "name": name, "heard": heard, "metres": d}  # fmt: skip
        return sorted(best.values(), key=lambda x: x["metres"])

    # ---- fetching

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
        self.errors = {}
        self.step = "starting"
        self._task = asyncio.create_task(self._update(bbox))

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _get(
        self, client: httpx.AsyncClient, source: str, url: str, **params: Any
    ) -> Any:
        host = SOURCES[source][1]
        self.step = f"downloading from {host}"
        async with client.stream("GET", url, params=params or None) as resp:
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            chunks = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > _MAX_BYTES:
                    raise ValueError("the answer is unexpectedly large")
                chunks.append(chunk)
                self.step = f"downloading from {host}: {size / 1e6:.0f} MB"
        try:
            return json.loads(b"".join(chunks))
        except json.JSONDecodeError as exc:
            raise ValueError("the answer isn't JSON") from exc

    async def _update(self, bbox: tuple[float, float, float, float]) -> None:
        s, w, n, e = bbox
        lat_c, lon_c = (s + n) / 2, (w + e) / 2
        radius = _metres(lat_c, lon_c, n, e) + 1000
        got: dict[str, Any] = {}
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=_TIMEOUT,
                follow_redirects=True,
                headers={"User-Agent": "pimon-map/1"},
            ) as client:
                plan: list[tuple[str, Callable[[], Any]]] = [
                    ("liamcottle", lambda: self._get(client, "liamcottle", LIAM_URL)),
                    ("meshmap", lambda: self._get(client, "meshmap", MESHMAP_URL)),
                    ("meshcore", lambda: self._get(client, "meshcore", MESHCORE_URL)),
                    ("packetbroker", lambda: self._get(
                        client, "packetbroker", TTN_URL,
                        **{"distanceWithin[latitude]": f"{lat_c:.5f}",
                           "distanceWithin[longitude]": f"{lon_c:.5f}",
                           "distanceWithin[distance]": f"{radius:.0f}"})),
                ]  # fmt: skip
                for name, fetch in plan:
                    try:
                        got[name] = await fetch()
                    except (httpx.HTTPError, ValueError) as exc:
                        self.errors[name] = str(exc) or type(exc).__name__
                        log.warning("mesh: %s: %s", name, self.errors[name])
            self.step = "saving"
            # Meshtastic needs at least one of its two maps; each other network
            # is replaced only when its own fetch worked.
            if "liamcottle" in got or "meshmap" in got:
                rows = meshtastic_rows(got.get("liamcottle"), got.get("meshmap"), bbox)
                via = "+".join(k for k in ("liamcottle", "meshmap") if k in got)
                await asyncio.to_thread(store, self.path, bbox, "meshtastic", via, rows)
            if "meshcore" in got:
                rows = meshcore_rows(got["meshcore"], bbox)
                await asyncio.to_thread(
                    store, self.path, bbox, "meshcore", "meshcore", rows
                )
            if "packetbroker" in got:
                rows = lorawan_rows(got["packetbroker"], bbox)
                await asyncio.to_thread(
                    store, self.path, bbox, "lorawan", "packetbroker", rows
                )
            self.step = ""
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            log.warning("mesh: saving failed: %s", exc)
            self.errors["saving"] = f"{type(exc).__name__}: {exc}"
            self.step = ""
        finally:
            self.updating = False
