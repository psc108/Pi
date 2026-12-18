"""ZIM files for the Kiwix catalogue item: download, list and delete them.

Two halves, like the other long-running jobs:

* `KiwixController` is used by the helper for status and to start, stop and
  tidy up downloads;
* `python -m pimon.helper.kiwix run-job` is the download, a transient unit
  (`pimon-kiwix.service`) that can run for hours.

A download is asked for by the file's path at Kiwix (pimon.catalogue.zim);
nothing else from the request reaches a URL. Files go to the Kiwix item's
library folder, as `<name>.zim` once complete and `.<name>.zim.part` until
then, so a stopped or failed download resumes where it left off. Once checked
against Kiwix's SHA-256 a file replaces any older edition of the same book and
the library file is rebuilt; kiwix-serve picks that up by itself.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pimon.catalogue.zim import (
    DOWNLOAD_BASE,
    ZimError,
    book_of,
    check_file,
    check_path,
    metalink_url,
    parse_metalink,
)
from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig, KiwixConfig
from pimon.helper.deploy import _read_json, _write_json
from pimon.helper.osupdate import CATALOGUE_UNIT
from pimon.helper.osupdate import KIWIX_UNIT as UNIT
from pimon.helper.protocol import HelperError

log = logging.getLogger("pimon.helper.kiwix")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
Opener = Callable[[urllib.request.Request, float], Any]
LibraryDir = Callable[[], "Path | None"]

_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_LAUNCH_GRACE_S = 15.0
_MAX_QUEUE = 20
_CHUNK = 1 << 20
_PROGRESS_EVERY_S = 2.0
_RETRIES = 3
_RETRY_WAIT_S = 10.0
# Kept free besides the file, so the Pi doesn't fill its disk to the last byte.
_SPARE_BYTES = 512 << 20
# Big enough for the largest ZIM on a slow line; a stopped one resumes.
_MAX_RUNTIME_S = 3 * 24 * 3600
_MAX_LOG_LINES = 200
_USER_AGENT = "pimon-kiwix/1"
_PART_RE = re.compile(r"^\.(?P<file>[a-z0-9][a-z0-9._-]{0,150}\.zim)\.part$")
_EMPTY_LIBRARY = '<library version="20110515"></library>\n'


class JobError(Exception):
    """A step failed; the message is shown on the dashboard."""


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    """Mirrors redirect between themselves; never let one send us to plain HTTP."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not newurl.startswith("https://"):
            raise urllib.error.HTTPError(
                newurl, code, "refusing a redirect away from HTTPS", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpsOnly)


def _open(req: urllib.request.Request, timeout: float) -> Any:
    return _OPENER.open(req, timeout=timeout)


def _now() -> float:
    return time.time()


def _fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


class KiwixController:
    def __init__(
        self,
        cfg: KiwixConfig,
        runner: Runner,
        library_dir: LibraryDir,
        config_path: Path = DEFAULT_CONFIG_PATH,
        opener: Opener = _open,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._run = runner
        self._library_dir = library_dir
        self.config_path = config_path
        self._open = opener
        self._sleep = sleep

    @property
    def job_file(self) -> Path:
        return self.cfg.state_dir / "job.json"

    def _active(self, unit: str) -> bool:
        try:
            proc = self._run(["systemctl", "is-active", unit], 10.0)
        except (FileNotFoundError, subprocess.SubprocessError):
            return False
        return proc.stdout.strip() in ("active", "activating")

    def _dir(self) -> Path:
        path = self._library_dir()
        if path is None:
            raise HelperError(
                "conflict", "install the Kiwix server from the catalogue first"
            )
        if not path.is_dir():
            raise HelperError(
                "failed", f"the library folder {path} is missing (a disk not mounted?)"
            )
        return path

    # ------------------------------------------------------------ status

    def _job(self) -> tuple[dict[str, Any] | None, bool]:
        running = self._active(UNIT)
        job = _read_json(self.job_file)
        if job and job.get("status") in ("starting", "running") and not running:
            if _now() - job.get("started", 0) < _LAUNCH_GRACE_S:
                running = True
            else:
                job.update(
                    status="stopped",
                    error="stopped before it finished; downloading again resumes it",
                    finished=job.get("finished") or _now(),
                )
        return job, running

    def status(self) -> dict[str, Any]:
        job, running = self._job()
        out: dict[str, Any] = {
            "configured": True,
            "installed": False,
            "running": running,
            "job": job,
        }
        path = self._library_dir()
        if path is None:
            return out
        out.update(installed=True, library_dir=str(path))
        if not path.is_dir():
            out["problem"] = f"the library folder {path} is missing"
            return out
        files, partial = [], []
        for f in sorted(path.iterdir()):
            try:
                st = f.stat()
            except OSError:
                continue
            if not f.is_file():
                continue
            if m := _PART_RE.match(f.name):
                partial.append({"file": m["file"], "size": st.st_size})
            elif f.suffix == ".zim" and not f.name.startswith("."):
                book, date = book_of(f.name)
                files.append({"file": f.name, "book": book, "date": date,
                              "size": st.st_size, "modified": st.st_mtime})  # fmt: skip
        usage = shutil.disk_usage(path)
        out.update(files=files, partial=partial, free=usage.free, total=usage.total)
        return out

    # ------------------------------------------------------------ manage

    def download(self, paths: Any) -> dict[str, Any]:
        if not isinstance(paths, list) or not paths or len(paths) > _MAX_QUEUE:
            raise HelperError("invalid", f"give 1 to {_MAX_QUEUE} ZIM files")
        try:
            queue = list(dict.fromkeys(check_path(p) for p in paths))
        except ZimError as exc:
            raise HelperError("invalid", str(exc)) from exc
        library = self._dir()
        if self._active(UNIT):
            raise HelperError("conflict", "a download is already running")
        if self._active(CATALOGUE_UNIT):
            raise HelperError(
                "conflict", "a catalogue install or removal is running; try again after"
            )
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        job = {
            "action": "download",
            "queue": queue,
            "done": [],
            "library_dir": str(library),
            "current": None,
            "bytes_done": 0,
            "bytes_total": 0,
            "status": "starting",
            "step": "launching",
            "started": _now(),
            "log": "",
        }
        _write_json(self.job_file, job)
        cmd = [
            "systemd-run", f"--unit={UNIT}", "--collect", "--quiet",
            f"--description=pimon: download {len(queue)} ZIM file(s)",
            f"--property=RuntimeMaxSec={_MAX_RUNTIME_S}",
            # A download must not starve the Pi's other work of disk or CPU.
            "--property=Nice=10", "--property=IOSchedulingClass=idle",
            "--", sys.executable, "-m", "pimon.helper.kiwix", "run-job",
            "--config", str(self.config_path),
        ]  # fmt: skip
        try:
            proc = self._run(cmd, 30.0)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            proc = subprocess.CompletedProcess(cmd, 1, "", str(exc))
        if proc.returncode != 0:
            job.update(status="failed", step="done", finished=_now(),
                       error="could not start the download")  # fmt: skip
            _write_json(self.job_file, job)
            raise HelperError(
                "failed", "could not start the download",
                {"output": (proc.stderr or proc.stdout).strip()},
            )  # fmt: skip
        log.info("kiwix: downloading %s", ", ".join(queue))
        return job

    def cancel(self) -> dict[str, Any]:
        if not self._active(UNIT):
            raise HelperError("conflict", "no download is running")
        self._run(["systemctl", "stop", UNIT], 60.0)
        job = _read_json(self.job_file) or {}
        job.update(status="stopped", step="done", finished=_now(),
                   error="stopped; downloading again resumes it")  # fmt: skip
        _write_json(self.job_file, job)
        log.info("kiwix: download stopped")
        return job

    def delete(self, name: Any, partial: Any = False) -> dict[str, Any]:
        try:
            filename = check_file(name)
        except ZimError as exc:
            raise HelperError("invalid", str(exc)) from exc
        library = self._dir()
        if self._active(UNIT):
            raise HelperError("conflict", "a download is running; stop it first")
        target = library / (f".{filename}.part" if partial is True else filename)
        if not target.is_file():
            raise HelperError("not_found", f"{target.name} is not in {library}")
        target.unlink()
        log.info("kiwix: deleted %s", target)
        if partial is not True:
            rebuild_library(library, self._run)
        return self.status()

    # ------------------------------------------------------------ the job

    def run_job(self) -> int:
        job = _read_json(self.job_file)
        if not job or job.get("action") != "download":
            log.error("no download to run")
            return 1
        lines: list[str] = []
        last_save = [0.0]

        def save(force: bool = True) -> None:
            if not force and _now() - last_save[0] < _PROGRESS_EVERY_S:
                return
            last_save[0] = _now()
            job["log"] = "\n".join(lines[-_MAX_LOG_LINES:])
            _write_json(self.job_file, job)

        def say(msg: str) -> None:
            lines.append(msg)
            log.info("%s", msg)
            save()

        job.update(status="running", step="starting", failed=[])
        save()
        library = Path(job["library_dir"])
        if not library.is_dir():
            return self._end(job, say, f"the library folder {library} is missing")
        # One file failing (gone from Kiwix, a bad checksum, no room) doesn't
        # stop the rest of the queue.
        for path in job["queue"]:
            job.update(current=path, bytes_done=0, bytes_total=0)
            try:
                check_path(path)
                self._fetch_one(library, path, job, say, save)
            except (JobError, ZimError) as exc:
                name = path.rsplit("/", 1)[-1]
                job["failed"].append({"path": path, "error": str(exc)})
                say(f"ERROR: {name}: {exc}")
                continue
            job["done"].append(path)
            save()
        job["current"] = None
        failed = job["failed"]
        if not failed:
            job.update(status="success", step="done", error=None, finished=_now())
            say(f"done: {len(job['done'])} file(s)")
            return 0
        if len(failed) == 1 and len(job["queue"]) == 1:
            return self._end(job, say, failed[0]["error"], logged=True)
        names = ", ".join(f["path"].rsplit("/", 1)[-1] for f in failed)
        return self._end(
            job, say, f"{len(failed)} of {len(job['queue'])} failed ({names}); "
            "see the log. Downloading them again resumes them", logged=True,
        )  # fmt: skip

    def _end(
        self,
        job: dict[str, Any],
        say: Callable[[str], None],
        error: str,
        logged: bool = False,
    ) -> int:
        job.update(status="failed", step="done", error=error, finished=_now())
        if not logged:
            say(f"ERROR: {error}")
        else:
            say(f"finished: {len(job['done'])} done, {len(job['failed'])} failed")
        return 1

    def _fetch_one(
        self,
        library: Path,
        path: str,
        job: dict[str, Any],
        say: Callable[[str], None],
        save: Callable[[bool], None],
    ) -> None:
        filename = path.rsplit("/", 1)[1]
        job["step"] = f"looking up {filename}"
        say(f"{filename}: reading Kiwix's checksum and mirrors")
        meta = parse_metalink(self._get(metalink_url(path)), filename)
        size, sha = meta["size"], meta["sha256"]
        # The mirrors Kiwix names, then Kiwix's own server.
        urls = [*meta["urls"], DOWNLOAD_BASE + path]
        job["bytes_total"] = size
        final = library / filename
        part = library / f".{filename}.part"
        if final.is_file() and final.stat().st_size == size:
            say(f"{filename}: already here")
            job["bytes_done"] = size
            self._replace_older(library, filename, say)
            return
        have = part.stat().st_size if part.is_file() else 0
        if have > size:
            part.unlink()
            have = 0
        free = shutil.disk_usage(library).free
        if size - have + _SPARE_BYTES > free:
            raise JobError(
                f"{filename} needs {_fmt_size(size - have)} more, but {library} has "
                f"only {_fmt_size(free)} free"
            )
        digest = hashlib.sha256()
        if have:
            job["step"] = f"checking the {_fmt_size(have)} already downloaded"
            say(f"{filename}: resuming at {_fmt_size(have)} of {_fmt_size(size)}")
            with part.open("rb") as f:
                while chunk := f.read(_CHUNK):
                    digest.update(chunk)
        else:
            say(f"{filename}: downloading {_fmt_size(size)}")
        job["step"] = f"downloading {filename}"
        digest = self._download(urls, part, size, digest, job, say, save)
        job["step"] = f"checking {filename}"
        if digest.hexdigest() != sha:
            part.unlink(missing_ok=True)
            raise JobError(
                f"{filename} does not match Kiwix's SHA-256, so it was deleted; "
                "try again"
            )
        part.chmod(0o644)
        os.replace(part, final)
        say(f"{filename}: checked and added")
        self._replace_older(library, filename, say)

    def _replace_older(
        self, library: Path, filename: str, say: Callable[[str], None]
    ) -> None:
        book, date = book_of(filename)
        for other in sorted(library.glob("*.zim")):
            if other.name == filename:
                continue
            other_book, other_date = book_of(other.name)
            if other_book == book and date and other_date and other_date < date:
                other.unlink()
                say(f"{other.name}: removed, replaced by {filename}")
        if not rebuild_library(library, self._run, say):
            raise JobError("the library file could not be rebuilt; see the log")

    def _get(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        for attempt in range(_RETRIES):
            try:
                with self._open(req, 60.0) as resp:
                    return bytes(resp.read(4 << 20))
            except (OSError, http.client.HTTPException) as exc:
                if attempt == _RETRIES - 1:
                    raise JobError(f"could not reach Kiwix ({url}): {exc}") from exc
                self._sleep(_RETRY_WAIT_S)
        raise AssertionError("unreachable")

    def _download(
        self,
        urls: list[str],
        part: Path,
        size: int,
        digest: Any,
        job: dict[str, Any],
        say: Callable[[str], None],
        save: Callable[[bool], None],
    ) -> Any:
        """Fill `part` up to `size` bytes, trying each mirror in turn and
        resuming where the last attempt stopped. Returns the SHA-256 so far."""
        for url in urls:
            host = url.split("/", 3)[2]
            for attempt in range(_RETRIES):
                have = part.stat().st_size if part.is_file() else 0
                if have == size:
                    return digest
                req = urllib.request.Request(url, headers={
                    "User-Agent": _USER_AGENT, "Range": f"bytes={have}-",
                })  # fmt: skip
                try:
                    with self._open(req, 60.0) as resp:
                        start = _range_start(resp)
                        if start != have:
                            # The mirror sent the whole file: start again.
                            digest, have = hashlib.sha256(), 0
                            part.write_bytes(b"")
                        with part.open("ab") as f:
                            while chunk := resp.read(_CHUNK):
                                if have + len(chunk) > size:
                                    raise JobError("the mirror sent more than the file")
                                f.write(chunk)
                                f.flush()
                                digest.update(chunk)
                                have += len(chunk)
                                job["bytes_done"] = have
                                save(False)
                    if have == size:
                        return digest
                    raise OSError(f"the connection ended at {_fmt_size(have)}")
                except (OSError, http.client.HTTPException) as exc:
                    say(f"{host}: {exc}")
                    # Keep only what the checksum has seen.
                    if part.is_file() and part.stat().st_size > have:
                        os.truncate(part, have)
                    job["bytes_done"] = have
                    if isinstance(exc, urllib.error.HTTPError) and exc.code < 500:
                        break  # this mirror doesn't have it: next one
                    if attempt < _RETRIES - 1:
                        self._sleep(_RETRY_WAIT_S)
        raise JobError(
            "no mirror could finish the download; downloading again resumes it"
        )


def _range_start(resp: Any) -> int:
    """Where the body starts in the file: 0 unless the server sent a range."""
    if getattr(resp, "status", 200) != 206:
        return 0
    m = re.match(r"bytes (\d+)-", resp.headers.get("Content-Range") or "")
    return int(m.group(1)) if m else -1


def rebuild_library(
    library: Path, runner: Runner, say: Callable[[str], None] | None = None
) -> bool:
    """Write library.xml afresh from the ZIM files in the folder. Each file is
    added on its own, so one unreadable file can't keep the rest out."""
    tmp = library / ".library.xml.new"
    tmp.unlink(missing_ok=True)
    tmp.write_text(_EMPTY_LIBRARY)
    ok = True
    for zim in sorted(library.glob("*.zim")):
        try:
            proc = runner(["kiwix-manage", str(tmp), "add", str(zim)], 600.0)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            proc = subprocess.CompletedProcess([], 1, "", str(exc))
        if proc.returncode != 0:
            ok = False
            msg = f"{zim.name}: kiwix-manage could not read it, left out of the library"
            log.warning("%s: %s", msg, (proc.stderr or proc.stdout).strip())
            if say:
                say(msg)
    tmp.chmod(0o644)
    # kiwix-serve notices the new file and reloads it.
    os.replace(tmp, library / "library.xml")
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pimon.helper.kiwix")
    parser.add_argument("command", choices=["status", "run-job"])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    from pimon.common import ConfigError
    from pimon.helper.catalogue import CatalogueController
    from pimon.helper.ops import run_command

    try:
        cfg = HelperConfig.load(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    catalogue = CatalogueController(cfg.catalogue, run_command, args.config)
    ctl = KiwixController(
        cfg.kiwix, run_command, catalogue.kiwix_library_dir, config_path=args.config
    )
    if args.command == "run-job":
        os.environ["PATH"] = _PATH
        return ctl.run_job()
    json.dump(ctl.status(), sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
