"""The receiving half of a map move: put the map's files on this Pi.

The hub asks the old map Pi for a snapshot (pimon.mapsvc.handover), then has
this Pi's helper pull each file from the hub (which relays it from the old
Pi) with a one-time ticket. Like the other long jobs it has two halves:

* `MapMoveController` checks the request and starts, stops and reports;
* `python -m pimon.helper.mapmove run-job` is the copy, a transient unit
  (`pimon-mapmove.service`) that can run for as long as a large map takes.

Every file is checked against the SHA-256 the old Pi worked out before it
is used. Map ZIM files go into the Kiwix item's library folder, under the
same `.<name>.part` name a Kiwix download uses until complete, so a stopped
move resumes. The databases replace this Pi's own: the map service is
stopped, they are put in place, and it is started again. A move makes this
Pi's map the old one's, so a database the old Pi didn't have is removed here.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import logging
import os
import pwd
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig, MapMoveConfig
from pimon.helper.deploy import _read_json, _write_json
from pimon.helper.kiwix import rebuild_library
from pimon.helper.osupdate import CATALOGUE_UNIT, KIWIX_UNIT, MAPMOVE_UNIT
from pimon.helper.protocol import HelperError
from pimon.mapsvc import DB_FILES, SERVICE_USER, handover_name_ok
from pimon.mapsvc import UNIT as MAP_UNIT

log = logging.getLogger("pimon.helper.mapmove")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
Opener = Callable[[urllib.request.Request, float], Any]
PathFn = Callable[[], "Path | None"]

UNIT = MAPMOVE_UNIT
TICKET_HEADER = "X-Pimon-Map-Ticket"
URL_RE = re.compile(r"^https?://[^\s/]{1,300}/api/maps/handover/blob$")
TICKET_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
INCOMING = ".incoming"

_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_LAUNCH_GRACE_S = 15.0
_CHUNK = 1 << 20
_PROGRESS_EVERY_S = 2.0
_RETRIES = 3
_RETRY_WAIT_S = 5.0
_SPARE_BYTES = 512 << 20
_MAX_RUNTIME_S = 2 * 24 * 3600
_MAX_FILE = 1 << 40
_MAX_LOG_LINES = 200


class JobError(Exception):
    """A step failed; the message is shown on the dashboard."""


def _open(req: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.urlopen(  # noqa: S310 - URL checked by URL_RE
        req, timeout=timeout, context=ssl.create_default_context()
    )


def _now() -> float:
    return time.time()


def _fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def check_files(files: Any) -> list[dict[str, Any]]:
    if not isinstance(files, list) or not 1 <= len(files) <= 30:
        raise HelperError("invalid", "files must be a list of 1 to 30 files")
    out, seen = [], set()
    for f in files:
        if not isinstance(f, dict):
            raise HelperError("invalid", "each file must be an object")
        kind, name = str(f.get("kind")), str(f.get("name"))
        size, sha = f.get("size"), str(f.get("sha256"))
        if not handover_name_ok(kind, name):
            raise HelperError("invalid", f"not a map file: {kind}/{name}")
        if (
            not isinstance(size, int)
            or isinstance(size, bool)
            or not (0 <= size <= _MAX_FILE)
        ):
            raise HelperError("invalid", f"{name}: bad size")
        if not SHA_RE.match(sha):
            raise HelperError("invalid", f"{name}: bad sha256")
        if (kind, name) in seen:
            raise HelperError("invalid", f"{name} is listed twice")
        seen.add((kind, name))
        out.append({"kind": kind, "name": name, "size": size, "sha256": sha})
    return out


class MapMoveController:
    def __init__(
        self,
        cfg: MapMoveConfig,
        runner: Runner,
        library_dir: PathFn,
        map_installed: Callable[[], bool],
        config_path: Path = DEFAULT_CONFIG_PATH,
        opener: Opener = _open,
        sleep: Callable[[float], None] = time.sleep,
        chown: Callable[[Path], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._run = runner
        self._library_dir = library_dir
        self._map_installed = map_installed
        self.config_path = config_path
        self._open = opener
        self._sleep = sleep
        self._chown = chown or _chown_to_service

    @property
    def job_file(self) -> Path:
        return self.cfg.state_dir / "job.json"

    def _active(self, unit: str) -> bool:
        try:
            proc = self._run(["systemctl", "is-active", unit], 10.0)
        except (FileNotFoundError, subprocess.SubprocessError):
            return False
        return proc.stdout.strip() in ("active", "activating")

    # ------------------------------------------------------------ status

    def status(self) -> dict[str, Any]:
        running = self._active(UNIT)
        job = _read_json(self.job_file)
        if job and job.get("status") in ("starting", "running") and not running:
            if _now() - job.get("started", 0) < _LAUNCH_GRACE_S:
                running = True
            else:
                job.update(
                    status="stopped",
                    finished=job.get("finished") or _now(),
                    error="stopped before it finished; moving again resumes it",
                )
        if job:
            job.pop("ticket", None)
        return {
            "configured": True,
            "map_installed": self._map_installed(),
            "running": running,
            "job": job,
        }

    # ------------------------------------------------------------ start / stop

    def start(self, request: dict[str, Any]) -> dict[str, Any]:
        url = str(request.get("url") or "")
        if not URL_RE.match(url):
            raise HelperError("invalid", "url is not a hub's map handover address")
        ticket = str(request.get("ticket") or "")
        if not TICKET_RE.match(ticket):
            raise HelperError("invalid", "ticket is malformed")
        source = str(request.get("source") or "")[:64]
        files = check_files(request.get("files"))
        if not self._map_installed():
            raise HelperError(
                "conflict", "install the Map item on this Pi from the catalogue first"
            )
        library = None
        if any(f["kind"] == "zim" for f in files):
            library = self._library_dir()
            if library is None:
                raise HelperError(
                    "conflict",
                    "the map has map ZIM files: install the Kiwix server "
                    "on this Pi from the catalogue first",
                )
            if not library.is_dir():
                raise HelperError(
                    "failed", f"the Kiwix library folder {library} is missing"
                )
        for unit, what in (
            (UNIT, "a map move is already running"),
            (KIWIX_UNIT, "a ZIM download is running; wait for it or stop it first"),
            (
                CATALOGUE_UNIT,
                "a catalogue install or removal is running; try again after",
            ),
        ):
            if self._active(unit):
                raise HelperError("conflict", what)
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        job = {
            "action": "import",
            "source": source,
            "url": url,
            "ticket": ticket,
            "files": files,
            "library_dir": str(library) if library else None,
            "done": [],
            "current": None,
            "bytes_done": 0,
            "bytes_total": sum(f["size"] for f in files),
            "status": "starting",
            "step": "launching",
            "started": _now(),
            "log": "",
        }
        _write_json(self.job_file, job)
        cmd = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            f"--description=pimon: move the map here from {source}",
            f"--property=RuntimeMaxSec={_MAX_RUNTIME_S}",
            "--property=Nice=10",
            "--property=IOSchedulingClass=idle",
            "--",
            sys.executable,
            "-m",
            "pimon.helper.mapmove",
            "run-job",
            "--config",
            str(self.config_path),
        ]
        try:
            proc = self._run(cmd, 30.0)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            proc = subprocess.CompletedProcess(cmd, 1, "", str(exc))
        if proc.returncode != 0:
            job.update(
                status="failed",
                step="done",
                finished=_now(),
                error="could not start the move",
            )
            job.pop("ticket", None)
            _write_json(self.job_file, job)
            raise HelperError(
                "failed",
                "could not start the move",
                {"output": (proc.stderr or proc.stdout).strip()},
            )
        log.info("map move from %s: %d file(s)", source, len(files))
        job.pop("ticket", None)
        return job

    def cancel(self) -> dict[str, Any]:
        if not self._active(UNIT):
            raise HelperError("conflict", "no map move is running")
        self._run(["systemctl", "stop", UNIT], 60.0)
        job = _read_json(self.job_file) or {}
        job.pop("ticket", None)
        job.update(
            status="stopped",
            step="done",
            finished=_now(),
            error="stopped; moving again resumes it",
        )
        _write_json(self.job_file, job)
        return job

    # ------------------------------------------------------------ the job

    def run_job(self) -> int:
        job = _read_json(self.job_file)
        if not job or job.get("action") != "import" or not job.get("ticket"):
            log.error("no map move to run")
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

        job.update(status="running", step="starting")
        save()
        try:
            self._run_steps(job, say, save)
        except (JobError, OSError) as exc:
            job.update(status="failed", step="done", error=str(exc), finished=_now())
            job.pop("ticket", None)
            say(f"ERROR: {exc}")
            return 1
        job.pop("ticket", None)
        job.update(
            status="success", step="done", error=None, finished=_now(), current=None
        )
        say(f"done: the map from {job['source']} is on this Pi")
        return 0

    def _run_steps(
        self,
        job: dict[str, Any],
        say: Callable[[str], None],
        save: Callable[[bool], None],
    ) -> None:
        files = check_files(job["files"])
        data_dir = self.cfg.data_dir
        if not data_dir.is_dir():
            raise JobError(f"{data_dir} is missing: is the Map item installed?")
        incoming = data_dir / INCOMING
        incoming.mkdir(mode=0o700, exist_ok=True)
        library = Path(job["library_dir"]) if job.get("library_dir") else None
        if any(f["kind"] == "zim" for f in files) and (
            library is None or not library.is_dir()
        ):
            raise JobError("the Kiwix library folder is missing")

        # Room for everything not here yet, on each disk.
        need: dict[Path, int] = {}
        for f in files:
            final, part = self._paths(f, incoming, library)
            if self._already(final, f):
                continue
            have = part.stat().st_size if part.is_file() else 0
            need[part.parent] = need.get(part.parent, 0) + max(0, f["size"] - have)
        for folder, n in need.items():
            free = shutil.disk_usage(folder).free
            if n + _SPARE_BYTES > free:
                raise JobError(
                    f"the map needs {_fmt_size(n)} more in {folder}, which has "
                    f"{_fmt_size(free)} free"
                )

        done_before = 0
        for f in files:
            job["current"] = f"{f['kind']}/{f['name']}"
            final, part = self._paths(f, incoming, library)
            if self._already(final, f):
                say(f"{f['name']}: already here")
            else:
                self._fetch(job, f, part, done_before, say, save)
                part.chmod(0o644 if f["kind"] == "zim" else 0o600)
                os.replace(part, final)
                say(f"{f['name']}: checked")
            done_before += f["size"]
            job["bytes_done"] = done_before
            job["done"].append(job["current"])
            save()
        job["current"] = None

        if library is not None:
            job["step"] = "rebuilding the Kiwix library"
            say("rebuilding the Kiwix library")
            if not rebuild_library(library, self._run, say):
                raise JobError(
                    "the Kiwix library file could not be rebuilt; see the log"
                )

        job["step"] = "putting the databases in place"
        say(f"stopping {MAP_UNIT} to put the databases in place")
        self._systemctl("stop", MAP_UNIT)
        try:
            sent = {f["name"] for f in files if f["kind"] == "db"}
            for name in DB_FILES:
                target = data_dir / name
                for extra in ("-wal", "-shm", "-journal"):
                    Path(f"{target}{extra}").unlink(missing_ok=True)
                if name in sent:
                    src = incoming / name
                    self._chown(src)
                    src.chmod(0o640)
                    os.replace(src, target)
                    say(f"{name}: in place")
                elif target.exists():
                    target.unlink()
                    say(f"{name}: removed (the old map Pi had none)")
        finally:
            shutil.rmtree(incoming, ignore_errors=True)
            say(f"starting {MAP_UNIT}")
            self._systemctl("start", MAP_UNIT)

    def _systemctl(self, action: str, unit: str) -> None:
        try:
            proc = self._run(["systemctl", action, unit], 90.0)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            raise JobError(f"systemctl {action} {unit}: {exc}") from exc
        if proc.returncode != 0:
            raise JobError(
                f"systemctl {action} {unit} failed: {(proc.stderr or '').strip()}"
            )

    @staticmethod
    def _paths(
        f: dict[str, Any], incoming: Path, library: Path | None
    ) -> tuple[Path, Path]:
        if f["kind"] == "zim":
            assert library is not None
            return library / f["name"], library / f".{f['name']}.part"
        return incoming / f["name"], incoming / f"{f['name']}.part"

    @staticmethod
    def _already(final: Path, f: dict[str, Any]) -> bool:
        if not final.is_file() or final.stat().st_size != f["size"]:
            return False
        digest = hashlib.sha256()
        with final.open("rb") as fh:
            while chunk := fh.read(_CHUNK):
                digest.update(chunk)
        return digest.hexdigest() == f["sha256"]

    def _fetch(
        self,
        job: dict[str, Any],
        f: dict[str, Any],
        part: Path,
        done_before: int,
        say: Callable[[str], None],
        save: Callable[[bool], None],
    ) -> None:
        name, size = f["name"], f["size"]
        url = f"{job['url']}/{f['kind']}/{name}"
        have = part.stat().st_size if part.is_file() else 0
        if have > size:
            part.unlink()
            have = 0
        digest = hashlib.sha256()
        if have:
            with part.open("rb") as fh:
                while chunk := fh.read(_CHUNK):
                    digest.update(chunk)
            say(f"{name}: resuming at {_fmt_size(have)} of {_fmt_size(size)}")
        else:
            say(f"{name}: copying {_fmt_size(size)} from {job['source']}")
        job["step"] = f"copying {name}"
        for attempt in range(_RETRIES):
            if have == size:
                break
            headers = {TICKET_HEADER: job["ticket"]}
            if have:
                headers["Range"] = f"bytes={have}-"
            req = urllib.request.Request(url, headers=headers)
            try:
                with self._open(req, 60.0) as resp:
                    if have and getattr(resp, "status", 200) != 206:
                        digest, have = hashlib.sha256(), 0
                        part.write_bytes(b"")
                    with part.open("ab") as out:
                        while chunk := resp.read(_CHUNK):
                            if have + len(chunk) > size:
                                raise JobError(f"{name}: more data than expected")
                            out.write(chunk)
                            digest.update(chunk)
                            have += len(chunk)
                            job["bytes_done"] = done_before + have
                            save(False)
                if have != size:
                    raise OSError(f"the connection ended at {_fmt_size(have)}")
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 404):
                    raise JobError(
                        f"{name}: the hub refused it (HTTP {exc.code}); the move was "
                        "stopped or has expired: start it again"
                    ) from exc
                say(f"{name}: HTTP {exc.code}")
            except (OSError, http.client.HTTPException) as exc:
                say(f"{name}: {exc}")
            if have != size:
                if part.is_file() and part.stat().st_size > have:
                    os.truncate(part, have)
                if attempt < _RETRIES - 1:
                    self._sleep(_RETRY_WAIT_S)
        if have != size:
            raise JobError(f"{name}: could not copy it; moving again resumes it")
        if digest.hexdigest() != f["sha256"]:
            part.unlink(missing_ok=True)
            raise JobError(
                f"{name} does not match the old Pi's SHA-256, so it was deleted; "
                "move again"
            )


def _chown_to_service(path: Path) -> None:
    try:
        pw = pwd.getpwnam(SERVICE_USER)
    except KeyError as exc:
        raise JobError(f"user {SERVICE_USER} is missing: install the Map item") from exc
    os.chown(path, pw.pw_uid, pw.pw_gid)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pimon.helper.mapmove")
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
    ctl = MapMoveController(
        cfg.mapmove,
        run_command,
        catalogue.kiwix_library_dir,
        catalogue.map_installed,
        config_path=args.config,
    )
    if args.command == "run-job":
        os.environ["PATH"] = _PATH
        return ctl.run_job()
    json.dump(ctl.status(), sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
