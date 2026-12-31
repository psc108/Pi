"""Markers people drop on the Map page, kept in markers.db for everyone to see."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator

SCHEMA = """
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
COLUMNS = ("id", "lat", "lon", "label", "note", "created", "created_by")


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
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.executescript(SCHEMA)
        return conn

    def list(self) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(self._connect()) as c:
            rows = c.execute(
                f"SELECT {', '.join(COLUMNS)} FROM map_markers ORDER BY id"
            ).fetchall()
        return [dict(zip(COLUMNS, r, strict=True)) for r in rows]

    def add(self, body: MarkerBody, user: str | None) -> int:
        with self._lock, contextlib.closing(self._connect()) as c, c:
            (count,) = c.execute("SELECT COUNT(*) FROM map_markers").fetchone()
            if count >= MAX_MARKERS:
                raise HTTPException(
                    status_code=409, detail=f"there are already {MAX_MARKERS} markers"
                )
            cur = c.execute(
                "INSERT INTO map_markers (lat, lon, label, note, created, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (body.lat, body.lon, body.label, body.note, time.time(), user),
            )
            assert cur.lastrowid is not None
            return cur.lastrowid

    def delete(self, marker_id: int) -> str:
        with self._lock, contextlib.closing(self._connect()) as c, c:
            row = c.execute(
                "SELECT label FROM map_markers WHERE id = ?", (marker_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="no such marker")
            c.execute("DELETE FROM map_markers WHERE id = ?", (marker_id,))
            return str(row[0])

    def count(self) -> int:
        if not self.path.exists():
            return 0
        with self._lock, contextlib.closing(self._connect()) as c:
            return int(c.execute("SELECT COUNT(*) FROM map_markers").fetchone()[0])


def write_markers_db(rows: list[tuple[Any, ...]], out: Path) -> None:
    """A markers.db holding `rows` (in COLUMNS order): how the hub hands its
    own markers, from before the Map item, to the first map Pi."""
    tmp = out.with_name(out.name + ".new")
    tmp.unlink(missing_ok=True)
    with contextlib.closing(sqlite3.connect(tmp)) as c, c:
        c.executescript(SCHEMA)
        c.executemany(
            f"INSERT INTO map_markers ({', '.join(COLUMNS)}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    tmp.replace(out)
