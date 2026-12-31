"""Postcodes for the Map page, from Ordnance Survey's Code-Point Open.

Code-Point Open (OS OpenData) gives a point for each of Great Britain's
postcode units: about 1.7 million, as OS grid eastings and northings. It has
no boundaries (OS sells those) and no Northern Ireland. An admin fetches it on
the Map page; the hub keeps it in its own SQLite file next to hub.db, so the
page works offline afterwards, and OS refreshes it every quarter.

Positions stay as eastings and northings: the page converts the view to the
grid and back, so nothing here converts 1.7 million points. Besides units
("SW1A 2AA") the file holds the centre of each sector ("SW1A 2"), district
("SW1A") and area ("SW"), for labels when zoomed out.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import hashlib
import io
import logging
import os
import re
import sqlite3
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException

log = logging.getLogger("pimon.hub.postcodes")

PRODUCT_URL = "https://api.os.uk/downloads/v1/products/CodePointOpen"
DOWNLOADS_URL = f"{PRODUCT_URL}/downloads"
ATTRIBUTION = (
    "Postcodes: contains OS data © Crown copyright and database right; "
    "contains Royal Mail data © Royal Mail copyright and database right"
)
_MAX_ZIP = 200 << 20
_MAX_CSV = 600 << 20
_TIMEOUT = httpx.Timeout(120.0, connect=15.0)

# Levels, finest first.
UNIT, SECTOR, DISTRICT, AREA = 0, 1, 2, 3
LEVELS = {"unit": UNIT, "sector": SECTOR, "district": DISTRICT, "area": AREA}
_MAX_POINTS = 6000

# A unit: outward code (area letters, district digit, optional digit/letter),
# a space, inward code (sector digit, two unit letters).
UNIT_RE = re.compile(r"^([A-Z]{1,2})([0-9][0-9A-Z]?) ([0-9])([A-Z]{2})$")
_QUERY_RE = re.compile(r"^([A-Z]{1,2})(?:([0-9][0-9A-Z]?)(?:\s*([0-9])([A-Z]{2})?)?)?$")


def parse_query(text: str) -> tuple[int, str] | None:
    """'sw1a2aa', 'SW1A 2', 'sw1a', 'SW' -> (level, label as stored)."""
    t = re.sub(r"\s+", " ", text.strip().upper())
    m = _QUERY_RE.match(t)
    if not m:
        return None
    # "SW1A2AA" and "B11AA" work without the space: the regex backtracks so
    # the inward code is a digit and two letters.
    area, district, sector, unit = m.groups()
    if unit:
        return UNIT, f"{area}{district} {sector}{unit}"
    if sector:
        return SECTOR, f"{area}{district} {sector}"
    if district:
        return DISTRICT, f"{area}{district}"
    return AREA, area


def _split(pc: str) -> tuple[str, str, str] | None:
    m = UNIT_RE.match(pc)
    if not m:
        return None
    area, district, sector, _ = m.groups()
    return area, f"{area}{district}", f"{area}{district} {sector}"


SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE place (
    level INTEGER NOT NULL,
    label TEXT NOT NULL,
    e     INTEGER NOT NULL,
    n     INTEGER NOT NULL,
    units INTEGER NOT NULL,
    PRIMARY KEY (level, label)
) WITHOUT ROWID;
"""
INDEX = "CREATE INDEX place_grid ON place (level, e, n);"


def build(zip_bytes: bytes, out: Path, version: str) -> dict[str, Any]:
    """Build the postcode file from a Code-Point Open CSV zip."""
    tmp = out.with_name(out.name + ".building")
    tmp.unlink(missing_ok=True)
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("the download is not a zip file") from exc
    members = [
        i
        for i in zf.infolist()
        if re.fullmatch(r"Data/CSV/[a-z]{1,2}\.csv", i.filename)
    ]
    if not members or sum(i.file_size for i in members) > _MAX_CSV:
        raise ValueError("the zip doesn't look like Code-Point Open")
    meta_txt = ""
    with contextlib.suppress(KeyError):
        meta_txt = zf.read("Doc/metadata.txt").decode("latin-1")[:4000]
    rm_date = re.search(r"RM UPDATE DATE:\s*(\d{8})", meta_txt)

    sums: dict[tuple[int, str], list[int]] = {}
    conn = sqlite3.connect(tmp)
    try:
        conn.executescript(SCHEMA)
        units = 0
        skipped = 0
        for info in members:
            rows = []
            with zf.open(info) as raw:
                text = io.TextIOWrapper(raw, encoding="ascii", newline="")
                for rec in csv.reader(text):
                    if len(rec) < 4:
                        skipped += 1
                        continue
                    pc = " ".join(rec[0].split())
                    parts = _split(pc)
                    try:
                        quality, e, n = int(rec[1]), int(rec[2]), int(rec[3])
                    except ValueError:
                        skipped += 1
                        continue
                    # Quality 90: no position. Anything off the grid is bad data.
                    if (
                        parts is None
                        or quality >= 90
                        or not (0 < e < 700000 and 0 < n < 1300000)
                    ):
                        skipped += 1
                        continue
                    rows.append((UNIT, pc, e, n, 1))
                    for level, label in zip(
                        (AREA, DISTRICT, SECTOR), parts, strict=True
                    ):
                        s = sums.setdefault((level, label), [0, 0, 0])
                        s[0] += e
                        s[1] += n
                        s[2] += 1
            conn.executemany("INSERT OR IGNORE INTO place VALUES (?, ?, ?, ?, ?)", rows)
            units += len(rows)
        if units < 1000:
            raise ValueError(f"only {units} postcodes in the download")
        conn.executemany(
            "INSERT INTO place VALUES (?, ?, ?, ?, ?)",
            (
                (level, label, round(s[0] / s[2]), round(s[1] / s[2]), s[2])
                for (level, label), s in sums.items()
            ),
        )
        conn.execute(INDEX)
        info_out = {
            "version": version,
            "royal_mail_date": rm_date.group(1) if rm_date else "",
            "units": units,
            "skipped": skipped,
            "built": time.time(),
        }
        conn.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [(k, str(v)) for k, v in info_out.items()],
        )
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp, out)
    return info_out


class Postcodes:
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
                detail="postcodes aren't loaded on the hub: an admin can fetch "
                "them on the Map page",
            )
        return sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)

    def _meta(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        try:
            with contextlib.closing(self._connect()) as c:
                return dict(c.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.Error as exc:
            log.warning("postcodes file %s: %s", self.path, exc)
            return {}

    def status(self) -> dict[str, Any]:
        meta = self._meta()
        return {
            "loaded": bool(meta),
            "version": meta.get("version", ""),
            "royal_mail_date": meta.get("royal_mail_date", ""),
            "units": int(meta.get("units", 0) or 0),
            "built": float(meta.get("built", 0) or 0),
            "updating": self.updating,
            "step": self.step,
            "error": self.error,
            "attribution": ATTRIBUTION,
        }

    def within(
        self, level: int, e1: float, n1: float, e2: float, n2: float
    ) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as c:
            rows = c.execute(
                "SELECT label, e, n FROM place WHERE level = ? AND e BETWEEN ? AND ? "
                "AND n BETWEEN ? AND ? LIMIT ?",
                (level, e1, e2, n1, n2, _MAX_POINTS + 1),
            ).fetchall()
        return {
            "points": [list(r) for r in rows[:_MAX_POINTS]],
            "more": len(rows) > _MAX_POINTS,
        }

    def nearest(self, e: float, n: float) -> dict[str, Any] | None:
        with contextlib.closing(self._connect()) as c:
            for r in (250, 1000, 4000, 16000):
                rows = c.execute(
                    "SELECT label, e, n, (e - ?) * (e - ?) + (n - ?) * (n - ?) AS d2 "
                    "FROM place WHERE level = 0 AND e BETWEEN ? AND ? "
                    "AND n BETWEEN ? AND ? ORDER BY d2 LIMIT 1",
                    (e, e, n, n, e - r, e + r, n - r, n + r),
                ).fetchall()
                # Only trust a hit inside the circle the box was drawn round.
                if rows and rows[0][3] <= r * r:
                    label, pe, pn, d2 = rows[0]
                    return {"label": label, "e": pe, "n": pn, "metres": d2**0.5}
        return None

    def find(self, text: str) -> dict[str, Any] | None:
        q = parse_query(text)
        if q is None:
            return None
        level, label = q
        with contextlib.closing(self._connect()) as c:
            row = c.execute(
                "SELECT label, e, n, units FROM place WHERE level = ? AND label = ?",
                (level, label),
            ).fetchone()
        if row is None:
            return None
        names = {UNIT: "unit", SECTOR: "sector", DISTRICT: "district", AREA: "area"}
        return {
            "label": row[0],
            "e": row[1],
            "n": row[2],
            "units": row[3],
            "level": names[level],
        }

    # ---- fetching from OS

    def start_update(self) -> None:
        if self.updating:
            raise HTTPException(status_code=409, detail="already fetching postcodes")
        self.updating = True
        self.error = ""
        self.step = "asking Ordnance Survey for the latest Code-Point Open"
        self._task = asyncio.create_task(self._update())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _update(self) -> None:
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=_TIMEOUT, follow_redirects=True
            ) as client:
                product = (await client.get(PRODUCT_URL)).raise_for_status().json()
                listing = (await client.get(DOWNLOADS_URL)).raise_for_status().json()
                pick = next(
                    (
                        d
                        for d in listing
                        if d.get("format") == "CSV" and d.get("area") == "GB"
                    ),
                    None,
                )
                if not pick or not str(pick.get("url", "")).startswith(
                    "https://api.os.uk/"
                ):
                    raise ValueError("OS's download list has no GB CSV file")
                size = int(pick.get("size") or 0)
                if not 0 < size <= _MAX_ZIP:
                    raise ValueError(f"unexpected download size {size}")
                self.step = f"downloading {size / 1e6:.0f} MB from Ordnance Survey"
                resp = (await client.get(pick["url"])).raise_for_status()
            data = resp.content
            if len(data) != size:
                raise ValueError(f"got {len(data)} bytes, OS said {size}")
            want = str(pick.get("md5", "")).lower()
            got = hashlib.md5(data, usedforsecurity=False).hexdigest()
            if want and got != want:
                raise ValueError("the download's checksum doesn't match OS's")
            self.step = "indexing the postcodes (a few minutes on a Pi)"
            info = await asyncio.to_thread(
                build, data, self.path, str(product.get("version", ""))
            )
            log.info("postcodes: %s units from Code-Point Open %s",
                     info["units"], info["version"])  # fmt: skip
            self.step = ""
        except (httpx.HTTPError, ValueError, KeyError, sqlite3.Error, OSError) as exc:
            log.warning("postcodes: fetch failed: %s", exc)
            self.error = f"{type(exc).__name__}: {exc}"
            self.step = ""
        finally:
            self.updating = False
