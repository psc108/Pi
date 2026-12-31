"""The sending half of a map move: snapshot and checksum what goes.

The map's databases are copied with SQLite's online backup, so a snapshot is
consistent even while the service is running. Map ZIM files are not copied
here, only checksummed where they lie: the new Pi pulls them straight from
the Kiwix library. Once a snapshot is ready the sender is "moving": it
refuses changes (markers, fetches) that the copy would leave behind, until the
hub clears the snapshot.

Used by the map service on a Pi, and by the hub for its own map data from
before the Map item existed.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from pimon.mapsvc import DB_FILES, MAP_ZIM_RE, handover_name_ok

log = logging.getLogger("pimon.mapsvc.handover")

_CHUNK = 1 << 20
MAX_ZIMS = 20

# Writes the database to the given path; False if there is nothing to send.
DbSource = Callable[[Path], bool]


def sha256_file(path: Path, stop: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            if stop is not None and stop.is_set():
                raise _Cancelled
            digest.update(chunk)
    return digest.hexdigest()


def backup_db(src: Path, dst: Path) -> bool:
    """A consistent copy of the SQLite file `src`, or False if it isn't there."""
    if not src.is_file():
        return False
    dst.unlink(missing_ok=True)
    with (
        contextlib.closing(sqlite3.connect(f"file:{src}?mode=ro", uri=True)) as s,
        contextlib.closing(sqlite3.connect(dst)) as d,
    ):
        s.backup(d)
    return True


class _Cancelled(Exception):
    pass


class Handover:
    def __init__(self, work_dir: Path, db_sources: dict[str, DbSource]) -> None:
        assert set(db_sources) <= set(DB_FILES)
        self.work_dir = work_dir
        self.db_sources = db_sources
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._zim_dir: Path | None = None
        self.state: dict[str, Any] = {"status": "idle"}

    @property
    def moving(self) -> bool:
        return self.state.get("status") in ("preparing", "ready")

    def refuse_if_moving(self) -> None:
        if self.moving:
            target = self.state.get("target") or "another Pi"
            raise HTTPException(
                status_code=409,
                detail=f"the map is moving to {target}; changes wait until it has",
            )

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.state)

    def start(
        self, target: str, zim_dir: str | None, zims: list[str]
    ) -> dict[str, Any]:
        if len(zims) > MAX_ZIMS or not all(MAP_ZIM_RE.match(z) for z in zims):
            raise HTTPException(status_code=422, detail="not a list of map ZIM files")
        folder: Path | None = None
        if zims:
            if not zim_dir or not zim_dir.startswith("/") or ".." in zim_dir.split("/"):
                raise HTTPException(status_code=422, detail="zim_dir must be absolute")
            folder = Path(zim_dir)
            missing = [z for z in zims if not (folder / z).is_file()]
            if missing:
                raise HTTPException(
                    status_code=404, detail=f"not in {folder}: {', '.join(missing)}"
                )
        with self._lock:
            if self.state.get("status") == "preparing":
                raise HTTPException(status_code=409, detail="already preparing a move")
            self._stop.clear()
            self._zim_dir = folder
            self.state = {
                "status": "preparing",
                "target": target[:64],
                "step": "starting",
                "files": [],
                "error": "",
                "started": time.time(),
            }
        self._thread = threading.Thread(
            target=self._prepare, args=(list(dict.fromkeys(zims)),), daemon=True
        )
        self._thread.start()
        return self.status()

    def _set(self, **kw: Any) -> None:
        with self._lock:
            self.state.update(kw)

    def _prepare(self, zims: list[str]) -> None:
        files: list[dict[str, Any]] = []
        try:
            shutil.rmtree(self.work_dir, ignore_errors=True)
            self.work_dir.mkdir(parents=True, mode=0o750)
            for name, source in self.db_sources.items():
                if self._stop.is_set():
                    raise _Cancelled
                self._set(step=f"copying {name}")
                out = self.work_dir / name
                if not source(out):
                    continue
                out.chmod(0o640)
                files.append(
                    {
                        "kind": "db",
                        "name": name,
                        "size": out.stat().st_size,
                        "sha256": sha256_file(out, self._stop),
                    }
                )
            for name in zims:
                assert self._zim_dir is not None
                self._set(step=f"checksumming {name}")
                path = self._zim_dir / name
                files.append(
                    {
                        "kind": "zim",
                        "name": name,
                        "size": path.stat().st_size,
                        "sha256": sha256_file(path, self._stop),
                    }
                )
        except _Cancelled:
            return
        except (OSError, sqlite3.Error) as exc:
            log.warning("handover: %s", exc)
            self._set(status="failed", step="", error=f"{type(exc).__name__}: {exc}")
            return
        total = sum(f["size"] for f in files)
        log.info("handover: %d file(s), %d bytes, ready", len(files), total)
        self._set(status="ready", step="", files=files, bytes=total)

    def path(self, kind: str, name: str) -> Path:
        """A file of the ready snapshot, to send."""
        if not handover_name_ok(kind, name):
            raise HTTPException(status_code=404, detail="not a map file")
        with self._lock:
            listed = self.state.get("status") == "ready" and any(
                f["kind"] == kind and f["name"] == name
                for f in self.state.get("files", [])
            )
        if not listed:
            raise HTTPException(status_code=404, detail="not part of this move")
        if kind == "db":
            return self.work_dir / name
        assert self._zim_dir is not None
        return self._zim_dir / name

    def clear(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
        shutil.rmtree(self.work_dir, ignore_errors=True)
        with self._lock:
            self.state = {"status": "idle"}
        return self.status()
