"""Disk images: a store on the hub, and writing them to disks on nodes.

Where images come from:

* the official Raspberry Pi OS list (the catalogue Raspberry Pi Imager uses):
  the hub downloads the image and checks it against the published SHA-256;
* uploads through the dashboard;
* folders of your own (`image_dirs`), listed but never changed.

Every image is checked once (decompressed and hashed), so a write can be
verified end to end. To write one, the hub gives the node a one-time ticket;
the node's helper downloads the image straight from the hub with it
(`/api/images/blob/{id}`, which needs no sign-in, only the ticket), writes it,
reads it back, then adds the first-boot settings (see pimon.hub.firstboot).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import lzma
import re
import secrets
import shutil
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from pimon.hub.config import HubConfig
from pimon.hub.control import AgentControl, require_csrf_header
from pimon.hub.firstboot import FirstBoot, Join, render
from pimon.hub.poller import Poller
from pimon.hub.store import Store

log = logging.getLogger("pimon.hub.images")

CATALOGUE_URL = "https://downloads.raspberrypi.com/os_list_imagingutility_v4.json"
CATALOGUE_TTL_S = 3600.0
TICKET_TTL_S = 6 * 3600.0
JOIN_CODE_TTL_S = 7 * 86400.0  # a written card may sit in a drawer a while
TICKET_HEADER = "x-pimon-image-ticket"
CHUNK = 1024 * 1024
SUFFIXES = {".img": "none", ".img.xz": "xz", ".img.gz": "gz"}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ +()-]{0,120}\.img(\.xz|\.gz)?$")
BLOB_PREFIX = "/api/images/blob/"

SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL,
    source          TEXT NOT NULL,
    path            TEXT NOT NULL UNIQUE,
    compression     TEXT NOT NULL,
    file_size       INTEGER,
    file_mtime      REAL,
    image_size      INTEGER,
    sha256          TEXT,
    download_sha256 TEXT,
    url             TEXT,
    release_date    TEXT,
    init_format     TEXT,
    devices         TEXT,
    status          TEXT NOT NULL,
    error           TEXT,
    progress        REAL,
    added           REAL NOT NULL,
    added_by        TEXT
);
CREATE TABLE IF NOT EXISTS image_tickets (
    digest   TEXT PRIMARY KEY,
    image_id INTEGER NOT NULL,
    node     TEXT,
    expires  REAL NOT NULL
);
"""
COLUMNS = (
    "id", "name", "source", "path", "compression", "file_size", "file_mtime",
    "image_size", "sha256", "download_sha256", "url", "release_date",
    "init_format", "devices", "status", "error", "progress", "added", "added_by",
)  # fmt: skip


def compression_of(name: str) -> str | None:
    for suffix, kind in SUFFIXES.items():
        if name.endswith(suffix):
            return kind
    return None


def flatten_catalogue(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Raspberry Pi OS images from Imager's list: the ones whose first-boot
    settings pimon knows how to write."""
    out: list[dict[str, Any]] = []

    def walk(items: list[dict[str, Any]]) -> None:
        for it in items:
            if "subitems" in it:
                walk(it["subitems"])
                continue
            name = str(it.get("name") or "")
            url = str(it.get("url") or "")
            sha = str(it.get("extract_sha256") or "")
            if (
                name.startswith("Raspberry Pi OS")
                and url.startswith("https://downloads.raspberrypi.com/")
                and url.endswith(".img.xz")
                and re.fullmatch(r"[0-9a-f]{64}", sha)
                and isinstance(it.get("extract_size"), int)
            ):
                out.append(
                    {
                        "name": name,
                        "url": url,
                        "release_date": it.get("release_date"),
                        "image_size": it["extract_size"],
                        "download_size": it.get("image_download_size"),
                        "sha256": sha,
                        "init_format": it.get("init_format"),
                        "devices": it.get("devices") or [],
                        "description": str(it.get("description") or "")[:300],
                    }
                )

    walk(data.get("os_list") or [])
    seen: set[str] = set()
    return [e for e in out if not (e["url"] in seen or seen.add(e["url"]))]


class _Cancelled(Exception):
    pass


class ImageStore:
    def __init__(self, cfg: HubConfig, store: Store) -> None:
        self.cfg = cfg
        self.store = store
        self.dir = cfg.image_store
        store.executescript(SCHEMA)
        self._queue: asyncio.Queue[int] | None = None
        self._task: asyncio.Task | None = None
        self._current: int | None = None
        self._cancel = threading.Event()
        self._catalogue: tuple[float, list[dict[str, Any]]] | None = None
        self._transport: httpx.BaseTransport | None = None  # tests

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        with contextlib.suppress(OSError):
            self.dir.mkdir(parents=True, exist_ok=True, mode=0o750)
        self._queue = asyncio.Queue()
        for row in self.list(scan=False):
            if row["status"] == "downloading":
                self._set(
                    row["id"],
                    status="failed",
                    progress=None,
                    error="interrupted by a hub restart; fetch it again",
                )
                with contextlib.suppress(OSError):
                    Path(row["path"] + ".part").unlink()
            elif row["status"] == "checking":
                self._queue.put_nowait(row["id"])
            elif row["status"] == "uploading":  # the hub stopped mid-upload
                self.store.execute("DELETE FROM images WHERE id = ?", (row["id"],))
        self.scan()
        self._task = asyncio.create_task(self._worker(), name="pimon-images")

    async def stop(self) -> None:
        self._cancel.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _worker(self) -> None:
        assert self._queue is not None
        while True:
            image_id = await self._queue.get()
            row = self.get(image_id)
            if row is None or row["status"] not in ("downloading", "checking"):
                continue
            self._current = image_id
            self._cancel.clear()
            try:
                await asyncio.to_thread(self._process, row)
            except Exception:  # noqa: BLE001 - one bad image must not stop the rest
                log.exception("image %s: processing failed", image_id)
                self._set(
                    image_id, status="failed", error="internal error; see the hub log"
                )
            finally:
                self._current = None

    def _enqueue(self, image_id: int) -> None:
        if self._queue is not None:
            self._queue.put_nowait(image_id)

    # ------------------------------------------------------------ rows

    def _row(self, values: tuple[Any, ...]) -> dict[str, Any]:
        row = dict(zip(COLUMNS, values, strict=True))
        row["devices"] = json.loads(row["devices"]) if row["devices"] else []
        return row

    def get(self, image_id: int) -> dict[str, Any] | None:
        rows = self.store.query(
            f"SELECT {', '.join(COLUMNS)} FROM images WHERE id = ?", (image_id,)
        )
        return self._row(rows[0]) if rows else None

    def list(self, scan: bool = True) -> list[dict[str, Any]]:
        if scan:
            self.scan()
        rows = self.store.query(
            f"SELECT {', '.join(COLUMNS)} FROM images ORDER BY added DESC"
        )
        return [self._row(r) for r in rows]

    def _set(self, image_id: int, **values: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in values)
        self.store.execute(
            f"UPDATE images SET {cols} WHERE id = ?", (*values.values(), image_id)
        )

    def _insert(self, **values: Any) -> int:
        values.setdefault("added", time.time())
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        image_id = self.store.execute(
            f"INSERT INTO images ({cols}) VALUES ({marks})", tuple(values.values())
        )
        assert image_id is not None
        return image_id

    # ------------------------------------------------------------ folders

    def scan(self) -> None:
        """Pick up new, changed and removed files in image_dirs."""
        known = {
            r[0]: (r[1], r[2], r[3])
            for r in self.store.query(
                "SELECT path, id, file_size, file_mtime FROM images "
                "WHERE source = 'folder'"
            )
        }
        present: set[str] = set()
        for folder in self.cfg.image_dirs:
            try:
                entries = sorted(folder.iterdir())
            except OSError as exc:
                log.warning("image_dirs %s: %s", folder, exc)
                continue
            for f in entries:
                kind = compression_of(f.name)
                if kind is None or not f.is_file():
                    continue
                st = f.stat()
                present.add(str(f))
                old = known.get(str(f))
                if old and old[1] == st.st_size and old[2] == st.st_mtime:
                    continue
                if old:
                    self._set(old[0], file_size=st.st_size, file_mtime=st.st_mtime,
                              status="checking", progress=0.0, error=None,
                              sha256=None, image_size=None)  # fmt: skip
                    self._enqueue(old[0])
                else:
                    image_id = self._insert(
                        name=f.name, source="folder", path=str(f), compression=kind,
                        file_size=st.st_size, file_mtime=st.st_mtime,
                        status="checking", progress=0.0,
                    )  # fmt: skip
                    self._enqueue(image_id)
        for path, (image_id, _, _) in known.items():
            if path not in present:
                self.store.execute("DELETE FROM images WHERE id = ?", (image_id,))

    # ------------------------------------------------------------ catalogue

    async def catalogue(self) -> list[dict[str, Any]]:
        if self._catalogue and time.time() - self._catalogue[0] < CATALOGUE_TTL_S:
            return self._catalogue[1]
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
                resp = await c.get(CATALOGUE_URL)
                resp.raise_for_status()
                entries = flatten_catalogue(resp.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(
                502, f"cannot fetch the Raspberry Pi OS list: {exc}"
            ) from exc
        self._catalogue = (time.time(), entries)
        return entries

    async def fetch(self, url: str, user: str | None) -> dict[str, Any]:
        entry = next((e for e in await self.catalogue() if e["url"] == url), None)
        if entry is None:
            raise HTTPException(404, "that image is not in the Raspberry Pi OS list")
        dup = self.store.query(
            "SELECT id FROM images WHERE url = ? AND status != 'failed'", (url,)
        )
        if dup:
            raise HTTPException(409, "that image is already in the store")
        self._room(int(entry.get("download_size") or 0))
        filename = url.rsplit("/", 1)[-1]
        image_id = self._insert(
            name=f"{entry['name']} ({entry['release_date']})", source="catalogue",
            path=str(self.dir / f"pending-{secrets.token_hex(4)}"), compression="xz",
            file_size=entry.get("download_size"), image_size=entry["image_size"],
            sha256=entry["sha256"], url=url, release_date=entry["release_date"],
            init_format=entry["init_format"], devices=json.dumps(entry["devices"]),
            status="downloading", progress=0.0, added_by=user,
        )  # fmt: skip
        # Failed attempts at the same image make way for this one.
        self.store.execute(
            "DELETE FROM images WHERE url = ? AND status = 'failed' AND id != ?",
            (url, image_id),
        )
        self._set(image_id, path=str(self.dir / f"{image_id}-{filename}"))
        self._enqueue(image_id)
        return self.get(image_id) or {}

    def _room(self, need: int) -> None:
        try:
            free = shutil.disk_usage(self.dir).free
        except OSError as exc:
            raise HTTPException(500, f"image store {self.dir}: {exc}") from exc
        if need and free - need < 1_000_000_000:
            raise HTTPException(
                507,
                f"not enough space in {self.dir}: {free / 1e9:.1f} GB free, "
                f"{need / 1e9:.1f} GB needed (and 1 GB spare)",
            )

    # ------------------------------------------------------------ uploads

    async def upload(
        self, request: Request, name: str, user: str | None
    ) -> dict[str, Any]:
        if not NAME_RE.match(name):
            raise HTTPException(
                422, "name must end in .img, .img.xz or .img.gz (letters, digits, "
                "spaces and ._+()- only)"
            )  # fmt: skip
        length = int(request.headers.get("content-length") or 0)
        self._room(length)
        image_id = self._insert(
            name=name, source="upload",
            path=str(self.dir / f"pending-{secrets.token_hex(4)}"),
            compression=compression_of(name) or "none", status="uploading",
            progress=0.0, added_by=user,
        )  # fmt: skip
        path = self.dir / f"{image_id}-{name.replace(' ', '_')}"
        part = path.with_name(path.name + ".part")
        size = 0
        try:
            with part.open("wb") as fh:
                async for chunk in request.stream():
                    await asyncio.to_thread(fh.write, chunk)
                    size += len(chunk)
            part.rename(path)
        except BaseException:
            with contextlib.suppress(OSError):
                part.unlink()
            self.store.execute("DELETE FROM images WHERE id = ?", (image_id,))
            raise
        if size == 0:
            path.unlink()
            self.store.execute("DELETE FROM images WHERE id = ?", (image_id,))
            raise HTTPException(422, "the upload was empty")
        self._set(image_id, path=str(path), file_size=size, status="checking")
        self._enqueue(image_id)
        return self.get(image_id) or {}

    # ------------------------------------------------------------ removal

    def delete(self, image_id: int) -> None:
        row = self.get(image_id)
        if row is None:
            raise HTTPException(404, "no such image")
        if row["source"] == "folder":
            raise HTTPException(
                409, "this image is in one of your image_dirs: delete the file there"
            )
        if self._current == image_id:
            self._cancel.set()
        for p in (Path(row["path"]), Path(row["path"] + ".part")):
            with contextlib.suppress(OSError):
                p.unlink()
        self.store.execute("DELETE FROM images WHERE id = ?", (image_id,))
        self.store.execute("DELETE FROM image_tickets WHERE image_id = ?", (image_id,))

    # ------------------------------------------------------------ tickets

    def ticket(self, image_id: int, node: str) -> str:
        now = time.time()
        self.store.execute("DELETE FROM image_tickets WHERE expires < ?", (now,))
        token = secrets.token_urlsafe(32)
        self.store.execute(
            "INSERT INTO image_tickets (digest, image_id, node, expires) "
            "VALUES (?, ?, ?, ?)",
            (hashlib.sha256(token.encode()).hexdigest(), image_id, node,
             now + TICKET_TTL_S),
        )  # fmt: skip
        return token

    def ticket_path(self, image_id: int, token: str) -> Path:
        digest = hashlib.sha256(token.encode()).hexdigest()
        rows = self.store.query(
            "SELECT image_id, expires FROM image_tickets WHERE digest = ?", (digest,)
        )
        if not rows or rows[0][0] != image_id or rows[0][1] < time.time():
            raise HTTPException(403, "no valid ticket for this image")
        row = self.get(image_id)
        if row is None or row["status"] != "ready":
            raise HTTPException(404, "the image is not available")
        return Path(row["path"])

    # ------------------------------------------------------------ the work

    def _process(self, row: dict[str, Any]) -> None:
        try:
            if row["status"] == "downloading":
                self._download(row)
                row = self.get(row["id"]) or row
            self._check(row)
        except _Cancelled:
            log.info("image %s: cancelled", row["id"])
        except (
            OSError,
            httpx.HTTPError,
            lzma.LZMAError,
            zlib.error,
            ValueError,
        ) as exc:
            log.warning("image %s (%s): %s", row["id"], row["name"], exc)
            self._set(row["id"], status="failed", progress=None, error=str(exc)[:500])
            if row["source"] == "catalogue":
                for p in (Path(row["path"]), Path(row["path"] + ".part")):
                    with contextlib.suppress(OSError):
                        p.unlink()

    def _progress(
        self, image_id: int, done: int, total: int, last: list[float]
    ) -> None:
        if self._cancel.is_set():
            raise _Cancelled
        now = time.monotonic()
        if now - last[0] >= 2 and total:
            last[0] = now
            self._set(image_id, progress=round(min(done / total, 1.0), 4))

    def _download(self, row: dict[str, Any]) -> None:
        path = Path(row["path"])
        part = path.with_name(path.name + ".part")
        total = int(row["file_size"] or 0)
        done = 0
        last = [0.0]
        log.info("image %s: downloading %s", row["id"], row["url"])
        with (
            httpx.Client(
                timeout=60, follow_redirects=True, transport=self._transport
            ) as c,
            c.stream("GET", row["url"]) as resp,
            part.open("wb") as fh,
        ):
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or total)
            for chunk in resp.iter_bytes(CHUNK):
                fh.write(chunk)
                done += len(chunk)
                self._progress(row["id"], done, total, last)
        part.rename(path)
        self._set(row["id"], file_size=done, status="checking", progress=0.0)

    def _check(self, row: dict[str, Any]) -> None:
        """Decompress and hash: the image's own size and SHA-256 (what the node
        verifies its write against) and the stored file's SHA-256."""
        path = Path(row["path"])
        st = path.stat()
        dec: Any = None
        if row["compression"] == "xz":
            dec = lzma.LZMADecompressor()
        elif row["compression"] == "gz":
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        img = hashlib.sha256()
        raw = hashlib.sha256()
        size = done = 0
        last = [0.0]
        with path.open("rb") as fh:
            while chunk := fh.read(CHUNK):
                raw.update(chunk)
                data = dec.decompress(chunk) if dec is not None else chunk
                img.update(data)
                size += len(data)
                done += len(chunk)
                self._progress(row["id"], done, st.st_size, last)
        if isinstance(dec, lzma.LZMADecompressor) and not dec.eof:
            raise ValueError("the file is truncated (the xz stream does not end)")
        sha = img.hexdigest()
        if row["source"] == "catalogue" and (
            sha != row["sha256"] or size != row["image_size"]
        ):
            raise ValueError(
                "the download does not match the published SHA-256; "
                "it was deleted, so fetch it again"
            )
        self._set(row["id"], status="ready", progress=None, error=None, sha256=sha,
                  image_size=size, download_sha256=raw.hexdigest(),
                  file_size=st.st_size)  # fmt: skip
        log.info("image %s (%s): ready, %d bytes", row["id"], row["name"], size)


# ---------------------------------------------------------------- API


class FetchBody(BaseModel):
    url: str = Field(max_length=500)


class WriteBody(BaseModel):
    image_id: int = Field(ge=1)
    disk: str = Field(pattern=r"^/dev/[A-Za-z0-9/_-]{1,60}$")
    disk_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    mode: Literal["join", "standalone"]
    settings: FirstBoot
    group: str | None = Field(default=None, max_length=64)
    assess: bool = True
    profile_id: int | None = Field(default=None, ge=1)


def public(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if k not in ("path", "file_mtime")}
    out["file"] = Path(row["path"]).name if row["source"] == "folder" else None
    return out


def create_images_router(
    cfg: HubConfig,
    store: Store,
    images: ImageStore,
    control: AgentControl,
    poller: Poller,
    registry: Any,
    profiles: Any = None,
) -> APIRouter:
    from pimon.hub.cluster import join_target

    router = APIRouter(prefix="/api")
    mutating = [Depends(require_csrf_header)]

    def audit(user: str | None, node: str, action: str, ok: bool, detail: str) -> None:
        store.audit_write(user, node, "image", action[:200], ok, detail[:500])

    @router.get("/images")
    async def list_images() -> Any:
        rows = await asyncio.to_thread(images.list)
        try:
            free = shutil.disk_usage(images.dir).free
        except OSError:
            free = None
        return {
            "images": [public(r) for r in rows],
            "store": str(images.dir),
            "free_bytes": free,
            "image_dirs": [str(d) for d in cfg.image_dirs],
            "join_ready": cfg.pimon_repo is not None,
        }

    @router.get("/images/catalogue")
    async def catalogue() -> Any:
        return {"images": await images.catalogue()}

    @router.post("/images/fetch", dependencies=mutating)
    async def fetch(request: Request, body: FetchBody) -> Any:
        user = request.scope.get("pimon.user")
        row = await images.fetch(body.url, user)
        await asyncio.to_thread(audit, user, "-", f"fetch image {row['name']}", True,
                                body.url)  # fmt: skip
        return public(row)

    @router.post("/images/upload", dependencies=mutating)
    async def upload(request: Request, name: str = Query(max_length=130)) -> Any:
        user = request.scope.get("pimon.user")
        row = await images.upload(request, name, user)
        await asyncio.to_thread(audit, user, "-", f"upload image {name}", True,
                                f"{row['file_size']} bytes")  # fmt: skip
        return public(row)

    @router.delete("/images/{image_id}", dependencies=mutating)
    async def delete(request: Request, image_id: int) -> Any:
        user = request.scope.get("pimon.user")
        row = images.get(image_id)
        await asyncio.to_thread(images.delete, image_id)
        await asyncio.to_thread(audit, user, "-", f"delete image {row and row['name']}",
                                True, "ok")  # fmt: skip
        return {"deleted": image_id}

    @router.get(BLOB_PREFIX.removeprefix("/api") + "{image_id}")
    def blob(request: Request, image_id: int) -> FileResponse:
        """For a node's helper, with the ticket from a write request: no
        sign-in (the auth middleware lets this path through)."""
        path = images.ticket_path(image_id, request.headers.get(TICKET_HEADER, ""))
        return FileResponse(path, media_type="application/octet-stream")

    @router.get("/nodes/{name}/disks")
    async def disks(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/disks")

    @router.get("/nodes/{name}/image")
    async def status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/image")

    @router.post("/nodes/{name}/image/stop", dependencies=mutating)
    async def stop(request: Request, name: str) -> Any:
        user = request.scope.get("pimon.user")
        out = await control.call(control.node(name), "POST", "/image/stop")
        await asyncio.to_thread(audit, user, name, "stop image write", True, "ok")
        return out

    @router.post("/nodes/{name}/image/start", dependencies=mutating)
    async def start(request: Request, name: str, body: WriteBody) -> Any:
        user = request.scope.get("pimon.user")
        state = control.node(name)
        row = images.get(body.image_id)
        if row is None or row["status"] != "ready":
            raise HTTPException(409, "that image isn't ready (still checking?)")
        profile = None
        profile_name = ""
        if body.profile_id is not None:
            from pimon.hub.profiles import Profile

            prow = profiles.get(body.profile_id) if profiles else None
            if prow is None:
                raise HTTPException(404, "no such profile")
            profile = Profile.model_validate(prow["spec"])
            profile_name = prow["name"]
        join = None
        code_id = None
        if body.mode == "join":
            if not cfg.pimon_repo:
                raise HTTPException(
                    409, "set pimon_repo in hub.yaml (where new Pis clone pimon from) "
                    "to write disks that join the cluster"
                )  # fmt: skip
            if body.settings.hostname in poller.nodes:
                raise HTTPException(
                    409, f"a node called {body.settings.hostname} already exists: "
                    "pick another hostname, or remove that node first"
                )  # fmt: skip
            code = registry.new_code(body.group, 1, JOIN_CODE_TTL_S, user, body.assess)
            code_id = code["id"]
            url, fp = join_target(cfg, request)
            join = Join(url=url, code=code["code"], repo=cfg.pimon_repo,
                        ca_fingerprint=fp)  # fmt: skip
        try:
            customise = await asyncio.to_thread(
                render, body.settings, body.mode, join, profile, profile_name
            )
        except RuntimeError as exc:
            raise HTTPException(500, str(exc)) from exc
        ticket = images.ticket(body.image_id, name)
        payload = {
            "disk": body.disk,
            "disk_id": body.disk_id,
            "image_name": row["name"],
            "init_format": (
                row["init_format"]
                if row["init_format"] in ("cloudinit-rpi", "systemd")
                else None
            ),
            "customise": customise,
            "source": {
                "scheme": "https" if cfg.tls_certfile else "http",
                "port": cfg.listen_port,
                "image_id": body.image_id,
                "ticket": ticket,
                "sha256": row["sha256"],
                "download_sha256": row["download_sha256"],
                "image_size": row["image_size"],
                "compression": row["compression"],
            },
        }
        what = (
            f"write {row['name']} to {body.disk} as {body.settings.hostname} "
            f"({body.mode}"
            + (f", group {body.group}" if body.mode == "join" and body.group else "")
            + (f", profile {profile_name}" if profile_name else "")
            + ")"
        )
        try:
            out = await control.call(state, "POST", "/image/start", payload)
        except HTTPException as exc:
            if code_id is not None:
                registry.revoke(code_id)
            detail = exc.detail
            msg = detail.get("message") if isinstance(detail, dict) else str(detail)
            await asyncio.to_thread(audit, user, name, what, False, str(msg))
            raise
        await asyncio.to_thread(
            audit, user, name, what, True,
            f"join code #{code_id}" if code_id else "standalone",
        )  # fmt: skip
        return out

    return router
