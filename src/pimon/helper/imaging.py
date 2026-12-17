"""Write a disk image from the hub's store to a disk attached to this node.

Two halves, like the stress test:

* `ImageWriter` serves the helper ops: list the disks, report status, start
  and stop a write. It returns quickly.
* `python -m pimon.helper.imaging` is the job, run as a transient unit
  (`pimon-image.service`): stream the image from the hub (with a one-time
  ticket), decompress it on the fly, write it to the disk, read it back to
  verify it, then put the first-boot files on its boot partition.

Safety: only whole disks with nothing in use on them are offered: no mounted
filesystem, no swap, no LVM/RAID/encryption on top, not read-only. The
request names the disk by its path *and* an id made from its serial, size and
model, so a card swapped in the meantime is refused, and the device is opened
O_EXCL, which the kernel refuses while anything on it is mounted.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import lzma
import os
import re
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig, ImagingConfig
from pimon.helper.deploy import LOG_TAIL_BYTES, _read_json, _write_json
from pimon.helper.deploy import UNIT as DEPLOY_UNIT
from pimon.helper.osupdate import CATALOGUE_UNIT, STRESS_UNIT
from pimon.helper.osupdate import UNIT as OS_UNIT
from pimon.helper.protocol import HelperError

log = logging.getLogger("pimon.helper.imaging")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
UNIT = "pimon-image.service"
CHUNK = 1024 * 1024
WRITE_BLOCK = 4 * 1024 * 1024
LSBLK_COLS = (
    "NAME,PATH,TYPE,SIZE,RM,RO,TRAN,MODEL,SERIAL,VENDOR,MOUNTPOINTS,FSTYPE,LABEL,"
    "HOTPLUG"
)
# Never offered, whatever lsblk says about them.
_SKIP = re.compile(r"^(loop|zram|ram|mtdblock|sr|fd|mmcblk\d+(boot\d+|rpmb))")
_STACKED = ("lvm", "crypt", "raid", "md", "dm", "mpath")
COMPRESSIONS = ("xz", "gz", "none")
INIT_FORMATS = ("cloudinit-rpi", "systemd")
BOOT_FILE_RE = re.compile(r"^[a-z][a-z0-9._-]{0,40}$")
TICKET_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_BOOT_FILE = 64 * 1024
_SYSTEM_MOUNTS = ("/", "/boot", "/boot/firmware", "/usr", "/var", "/home")


def _now() -> float:
    return time.time()


def _bool(v: Any) -> bool:
    """lsblk gives true/false, or "1"/"0" in older versions."""
    if isinstance(v, str):
        return v.strip() in ("1", "true")
    return bool(v)


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _swaps(path: Path = Path("/proc/swaps")) -> set[str]:
    try:
        lines = path.read_text().splitlines()[1:]
    except OSError:
        return set()
    return {line.split()[0] for line in lines if line.strip()}


def disk_id(path: str, serial: str, size: int, model: str) -> str:
    """What the dashboard must send back: a different card in the same reader
    (or the same path after a re-plug) gets a different id."""
    raw = f"{path}|{serial}|{size}|{model}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def partition_path(disk: str, n: int) -> str:
    """/dev/sda -> /dev/sda1; /dev/mmcblk0, /dev/nvme0n1 -> ...p1."""
    return f"{disk}p{n}" if disk[-1].isdigit() else f"{disk}{n}"


def _collect(dev: dict[str, Any], swaps: set[str]) -> dict[str, Any]:
    """Everything on a disk and below it: mounts, swap, stacked devices
    (LVM, RAID, dm-crypt) and partitions."""
    out: dict[str, Any] = {"mounts": [], "stacked": [], "swap": False, "parts": []}

    def walk(node: dict[str, Any], top: bool) -> None:
        points = [m for m in (node.get("mountpoints") or []) if m]
        if node.get("mountpoint"):
            points.append(node["mountpoint"])
        if "[SWAP]" in points or node.get("path") in swaps:
            out["swap"] = True
        out["mounts"].extend(m for m in points if m != "[SWAP]")
        t = str(node.get("type") or "")
        if not top and t.startswith(_STACKED):
            out["stacked"].append(t)
        if not top and t == "part":
            out["parts"].append(
                {
                    "path": node.get("path"),
                    "size": _int(node.get("size")),
                    "fstype": node.get("fstype"),
                    "label": node.get("label"),
                }
            )
        for child in node.get("children") or []:
            walk(child, False)

    walk(dev, True)
    return out


def parse_lsblk(data: dict[str, Any], swaps: set[str]) -> list[dict[str, Any]]:
    """Whole disks from `lsblk -J`, each with whether it may be written and,
    if not, why."""
    disks: list[dict[str, Any]] = []
    for dev in data.get("blockdevices") or []:
        name = str(dev.get("name") or "")
        if dev.get("type") != "disk" or _SKIP.match(name):
            continue
        found = _collect(dev, swaps)
        mounts, stacked, swap, parts = (
            found["mounts"],
            found["stacked"],
            found["swap"],
            found["parts"],
        )
        path = str(dev.get("path") or f"/dev/{name}")
        size = _int(dev.get("size"))
        serial = str(dev.get("serial") or "").strip()
        model = str(dev.get("model") or "").strip()
        vendor = str(dev.get("vendor") or "").strip()
        reasons: list[str] = []
        system = any(m in _SYSTEM_MOUNTS or m.startswith("/boot") for m in mounts)
        if system:
            reasons.append("this node runs from it")
        elif mounts:
            reasons.append("mounted at " + ", ".join(sorted(set(mounts))))
        if swap:
            reasons.append("used for swap")
        if stacked:
            reasons.append("part of " + "/".join(sorted(set(stacked))))
        if _bool(dev.get("ro")):
            reasons.append("read-only (check an SD card's lock switch)")
        if size == 0:
            reasons.append("no media in the reader")
        disks.append(
            {
                "path": path,
                "name": name,
                "id": disk_id(path, serial, size, model),
                "size": size,
                "model": model,
                "vendor": vendor,
                "serial": serial,
                "transport": dev.get("tran"),
                "removable": _bool(dev.get("rm")) or _bool(dev.get("hotplug")),
                "system": system,
                "partitions": parts,
                "usable": not reasons,
                "reason": "; ".join(reasons),
            }
        )
    return disks


def detect_init_format(boot: Path, root: Path | None) -> str | None:
    """How the image applies first-boot settings: cloud-init (Raspberry Pi
    OS Trixie onwards) or Imager's older firstrun.sh via the kernel command
    line (Bookworm)."""
    if root is not None and (root / "etc/cloud/cloud.cfg").exists():
        return "cloudinit-rpi"
    if any((boot / f).exists() for f in ("user-data", "meta-data")):
        return "cloudinit-rpi"
    if (boot / "cmdline.txt").exists():
        return "systemd"
    return None


CONFIG_START = "# >>> pimon profile"
CONFIG_END = "# <<< pimon profile"
# Options the kernel takes more than once: adding one never replaces another.
_MULTI = {"console", "modprobe.blacklist", "module_blacklist"}
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:,=/+@-]{1,200}$")


def _key(token: str) -> str:
    return token.split("=", 1)[0]


def edit_cmdline(line: str, add: list[str], remove: list[str]) -> str:
    """Remove options (by exact value, or every value of a bare key), then add
    options, replacing an existing value of the same key."""
    tokens = line.split()
    for r in remove:
        tokens = [t for t in tokens if t != r and ("=" in r or _key(t) != r)]
    for a in add:
        if a in tokens:
            continue
        if "=" in a and _key(a) not in _MULTI:
            tokens = [t for t in tokens if _key(t) != _key(a)]
        tokens.append(a)
    return " ".join(tokens)


def apply_boot_edits(boot: Path, edits: dict[str, Any]) -> list[str]:
    """A profile's config.txt lines (in a marked block, replaced on a re-run)
    and kernel command line changes."""
    done: list[str] = []
    lines = edits.get("config_txt") or []
    if lines:
        cfg = boot / "config.txt"
        text = cfg.read_text() if cfg.exists() else ""
        text = re.sub(
            rf"\n?{re.escape(CONFIG_START)}.*?{re.escape(CONFIG_END)}[^\n]*\n?",
            "\n",
            text,
            flags=re.S,
        )
        block = "\n".join(
            [f"{CONFIG_START}: {edits.get('name') or 'profile'}", "[all]", *lines,
             CONFIG_END]
        )  # fmt: skip
        cfg.write_text(text.rstrip("\n") + "\n\n" + block + "\n")
        done.append("config.txt")
    add = edits.get("cmdline_add") or []
    remove = edits.get("cmdline_remove") or []
    if add or remove:
        cmdline = boot / "cmdline.txt"
        if not cmdline.exists():
            raise HelperError("failed", "the image has no cmdline.txt to change")
        line = cmdline.read_text().strip().splitlines()[0]
        cmdline.write_text(edit_cmdline(line, add, remove) + "\n")
        done.append("cmdline.txt options")
    return done


def apply_boot_files(
    boot: Path, files: dict[str, str], cmdline_append: str | None = None
) -> list[str]:
    """Write first-boot files onto a mounted boot (FAT) partition. Returns
    what was written, for the log."""
    done: list[str] = []
    for name, text in files.items():
        (boot / name).write_text(text)
        done.append(name)
    if cmdline_append:
        cmdline = boot / "cmdline.txt"
        if not cmdline.exists():
            raise HelperError("failed", "the image has no cmdline.txt to extend")
        line = cmdline.read_text().strip().splitlines()[0]
        if cmdline_append not in line:
            cmdline.write_text(f"{line} {cmdline_append}\n")
        done.append("cmdline.txt")
    return done


def _validate_customise(c: Any) -> dict[str, Any] | None:
    if c is None:
        return None
    if not isinstance(c, dict):
        raise HelperError("invalid", "customise must be an object")
    out: dict[str, Any] = {"mode": str(c.get("mode") or "")[:20]}
    for fmt in INIT_FORMATS:
        spec = c.get(fmt)
        if spec is None:
            continue
        files = spec.get("files") if isinstance(spec, dict) else None
        if not isinstance(files, dict):
            raise HelperError("invalid", f"customise.{fmt}.files must be an object")
        for name, text in files.items():
            if not BOOT_FILE_RE.match(str(name)) or not isinstance(text, str):
                raise HelperError("invalid", f"bad boot file {name!r}")
            if len(text.encode()) > MAX_BOOT_FILE:
                raise HelperError("invalid", f"boot file {name} is too large")
        append = spec.get("cmdline_append")
        if append is not None and (
            not isinstance(append, str) or "\n" in append or len(append) > 400
        ):
            raise HelperError("invalid", "cmdline_append must be one short line")
        out[fmt] = {"files": files, "cmdline_append": append}
    if not any(fmt in out for fmt in INIT_FORMATS):
        raise HelperError("invalid", "customise needs cloudinit-rpi or systemd files")
    edits = c.get("boot_edits")
    if edits is not None:
        if not isinstance(edits, dict):
            raise HelperError("invalid", "boot_edits must be an object")
        lines = edits.get("config_txt") or []
        if (
            not isinstance(lines, list)
            or len(lines) > 100
            or not all(
                isinstance(x, str) and len(x) <= 200 and "\n" not in x and "\r" not in x
                for x in lines
            )
        ):
            raise HelperError("invalid", "boot_edits.config_txt: up to 100 short lines")
        for k in ("cmdline_add", "cmdline_remove"):
            toks = edits.get(k) or []
            if (
                not isinstance(toks, list)
                or len(toks) > 40
                or not all(isinstance(t, str) and _TOKEN_RE.match(t) for t in toks)
            ):
                raise HelperError("invalid", f"boot_edits.{k}: kernel options only")
        out["boot_edits"] = {
            "name": str(edits.get("name") or "")[:64],
            "config_txt": lines,
            "cmdline_add": edits.get("cmdline_add") or [],
            "cmdline_remove": edits.get("cmdline_remove") or [],
        }
    return out


class ImageWriter:
    def __init__(
        self,
        cfg: ImagingConfig,
        runner: Runner,
        config_path: Path = DEFAULT_CONFIG_PATH,
    ) -> None:
        self.cfg = cfg
        self._run_cmd = runner
        self.config_path = config_path
        self._stopping = threading.Event()

    @property
    def state_file(self) -> Path:
        return self.cfg.state_dir / "state.json"

    @property
    def log_file(self) -> Path:
        return self.cfg.state_dir / "image.log"

    def _active(self, unit: str) -> bool:
        try:
            proc = self._run_cmd(["systemctl", "is-active", unit], 10.0)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HelperError("failed", f"systemctl failed: {exc}") from exc
        return proc.stdout.strip() in ("active", "activating", "reloading")

    def running(self) -> bool:
        return self._active(UNIT)

    def disks(self) -> list[dict[str, Any]]:
        proc = self._run_cmd(["lsblk", "-J", "-b", "-o", LSBLK_COLS], 30.0)
        if proc.returncode != 0:
            raise HelperError(
                "failed", "lsblk failed", {"output": (proc.stderr or "").strip()}
            )
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            raise HelperError("failed", f"lsblk gave bad JSON: {exc}") from exc
        return parse_lsblk(data, _swaps())

    def _log_tail(self) -> str:
        try:
            with self.log_file.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - LOG_TAIL_BYTES))
                data = fh.read().decode("utf-8", "replace")
        except OSError:
            return ""
        return data if size <= LOG_TAIL_BYTES else "…" + data.split("\n", 1)[-1]

    # ------------------------------------------------------------ helper ops

    def status(self) -> dict[str, Any]:
        job = _read_json(self.state_file)
        if job:
            job.get("source", {}).pop("ticket", None)
            job.pop("customise", None)
        return {
            "configured": True,
            "running": self.running(),
            "job": job,
            "log": self._log_tail(),
        }

    def start(self, request: dict[str, Any]) -> dict[str, Any]:
        src = request.get("source")
        if not isinstance(src, dict):
            raise HelperError("invalid", "source must be an object")
        url = str(src.get("url") or "")
        if not re.match(r"^https?://[^\s/]+/api/images/blob/[0-9]+$", url):
            raise HelperError("invalid", "source.url is not a hub image address")
        ticket = str(src.get("ticket") or "")
        if not TICKET_RE.match(ticket):
            raise HelperError("invalid", "source.ticket is malformed")
        sha = str(src.get("sha256") or "")
        if not SHA_RE.match(sha):
            raise HelperError("invalid", "source.sha256 must be 64 hex digits")
        size = src.get("image_size")
        if not isinstance(size, int) or size <= 0:
            raise HelperError("invalid", "source.image_size must be a positive int")
        compression = src.get("compression")
        if compression not in COMPRESSIONS:
            raise HelperError("invalid", f"compression must be {COMPRESSIONS}")
        init_format = request.get("init_format")
        if init_format is not None and init_format not in INIT_FORMATS:
            raise HelperError("invalid", f"init_format must be {INIT_FORMATS}")
        customise = _validate_customise(request.get("customise"))

        want_path = str(request.get("disk") or "")
        want_id = str(request.get("disk_id") or "")
        disk = next((d for d in self.disks() if d["path"] == want_path), None)
        if disk is None:
            raise HelperError("not_found", f"{want_path} is not a disk on this node")
        if disk["id"] != want_id:
            raise HelperError(
                "conflict",
                f"{want_path} is not the disk you picked (it was replaced or "
                "re-plugged); refresh the list and pick it again",
            )
        if not disk["usable"]:
            raise HelperError("forbidden", f"{want_path}: {disk['reason']}")
        if disk["size"] < size:
            raise HelperError(
                "invalid",
                f"{want_path} holds {disk['size']} bytes; the image needs {size}",
            )
        for unit, what in (
            (UNIT, "an image write"),
            (STRESS_UNIT, "a stress test"),
            (OS_UNIT, "an OS update job"),
            (DEPLOY_UNIT, "a pimon deploy"),
            (CATALOGUE_UNIT, "a catalogue install or removal"),
        ):
            if self._active(unit):
                raise HelperError("conflict", f"{what} is running")

        job = {
            "status": "starting",
            "phase": "launching",
            "started": _now(),
            "image": str(request.get("image_name") or "")[:200],
            "disk": {k: disk[k] for k in ("path", "id", "size", "model", "serial")},
            "source": {
                "url": url,
                "ticket": ticket,
                "sha256": sha,
                "download_sha256": (
                    src.get("download_sha256")
                    if SHA_RE.match(str(src.get("download_sha256") or ""))
                    else None
                ),
                "image_size": size,
                "compression": compression,
            },
            "init_format": init_format,
            "customise": customise,
            "mode": customise["mode"] if customise else "plain",
            "written": 0,
            "verified": 0,
        }
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_json(self.state_file, job)
        cmd = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            "--description=pimon disk image write",
            "--property=RuntimeMaxSec=21600",
            "--",
            sys.executable,
            "-m",
            "pimon.helper.imaging",
            "--config",
            str(self.config_path),
        ]
        proc = self._run_cmd(cmd, 30.0)
        if proc.returncode != 0:
            job.update(
                status="failed", error="could not start the job", finished=_now()
            )
            job["source"].pop("ticket", None)
            _write_json(self.state_file, job)
            raise HelperError(
                "failed",
                "could not start the image write",
                {"output": (proc.stderr or proc.stdout).strip()},
            )
        log.info("image write started: %s -> %s", job["image"], want_path)
        return self.status()["job"] or {}

    def stop(self) -> dict[str, Any]:
        if not self.running():
            raise HelperError("conflict", "no image write is running")
        proc = self._run_cmd(["systemctl", "stop", "--no-block", UNIT], 30.0)
        if proc.returncode != 0:
            raise HelperError(
                "failed", "could not stop the write", {"output": proc.stderr.strip()}
            )
        return {"stopping": True}

    # ------------------------------------------------------------ the job

    def run_job(self, mounter: Mounter | None = None) -> int:
        job = _read_json(self.state_file)
        if not job:
            log.error("no job in %s", self.state_file)
            return 2
        mounter = mounter or Mounter(self._run_cmd)
        with contextlib.suppress(ValueError):  # not the main thread (tests)
            signal.signal(signal.SIGTERM, lambda *_: self._stopping.set())
        src = job["source"]
        path = job["disk"]["path"]
        job.update(status="running", error=None)

        with self.log_file.open("w") as logfh:

            def say(msg: str) -> None:
                logfh.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
                logfh.flush()

            def save() -> None:
                _write_json(self.state_file, job)

            def phase(name: str) -> None:
                job["phase"] = name
                save()

            try:
                say(f"writing {job['image'] or 'image'} to {path} ({job['mode']})")
                phase("writing")
                self._write(job, src, path, say, save)
                phase("verifying")
                self._verify(job, src, path, say, save)
                if job.get("customise"):
                    phase("first-boot setup")
                    self._customise(job, path, mounter, say)
                job.update(status="done", phase="done", finished=_now())
                say("done: the disk is ready to boot")
            except _Stopped:
                job.update(status="stopped", phase="stopped", finished=_now())
                job["error"] = "stopped; the disk is incomplete, so write it again"
                say("STOPPED: " + job["error"])
            except (
                HelperError,
                OSError,
                ValueError,
                lzma.LZMAError,
                zlib.error,
            ) as exc:
                msg = exc.message if isinstance(exc, HelperError) else str(exc)
                job.update(status="failed", phase="failed", error=msg, finished=_now())
                say(f"FAILED: {msg}")
            finally:
                src.pop("ticket", None)
                save()
        return 0 if job["status"] == "done" else 1

    def _write(
        self,
        job: dict[str, Any],
        src: dict[str, Any],
        path: str,
        say: Callable[[str], None],
        save: Callable[[], None],
    ) -> None:
        size = src["image_size"]
        req = urllib.request.Request(
            src["url"], headers={"X-Pimon-Image-Ticket": src["ticket"]}
        )
        dec: Any = None
        if src["compression"] == "xz":
            dec = lzma.LZMADecompressor()
        elif src["compression"] == "gz":
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        dl_hash = hashlib.sha256()
        img_hash = hashlib.sha256()
        written = 0
        last = 0.0
        t0 = time.monotonic()
        # O_EXCL on a block device: the kernel refuses if anything has it
        # mounted or claimed, closing the gap since the disk was listed.
        fd = os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CLOEXEC)
        try:
            ctx = ssl.create_default_context()
            try:
                resp = urllib.request.urlopen(
                    req, timeout=60, context=ctx
                )  # noqa: S310
            except urllib.error.HTTPError as exc:
                raise HelperError(
                    "failed", f"the hub refused the download (HTTP {exc.code})"
                ) from exc
            except urllib.error.URLError as exc:
                raise HelperError(
                    "failed", f"cannot reach the hub: {exc.reason}"
                ) from exc
            pending = bytearray()
            with resp:
                while True:
                    if self._stopping.is_set():
                        raise _Stopped
                    chunk = resp.read(CHUNK)
                    if not chunk:
                        break
                    dl_hash.update(chunk)
                    data = dec.decompress(chunk) if dec is not None else chunk
                    if written + len(pending) + len(data) > size:
                        raise HelperError(
                            "failed", "the image is larger than the hub said"
                        )
                    img_hash.update(data)
                    pending += data
                    if len(pending) >= WRITE_BLOCK:
                        written += _write_all(fd, pending)
                        pending.clear()
                    now = time.monotonic()
                    if now - last >= 2:
                        last = now
                        job["written"] = written
                        job["rate"] = round(written / max(now - t0, 0.1))
                        save()
                if isinstance(dec, lzma.LZMADecompressor) and not dec.eof:
                    raise HelperError("failed", "the download ended early")
                if pending:
                    written += _write_all(fd, pending)
            os.fsync(fd)
        finally:
            os.close(fd)
        job["written"] = written
        if written != size or img_hash.hexdigest() != src["sha256"]:
            _spoil(path)
            raise HelperError(
                "failed",
                f"the image did not check out (got {written} bytes, sha256 "
                f"{img_hash.hexdigest()[:12]}…); its start was wiped so the disk "
                "won't boot half-written",
            )
        want_dl = src.get("download_sha256")
        if want_dl and dl_hash.hexdigest() != want_dl:
            _spoil(path)
            raise HelperError("failed", "the download's checksum did not match")
        secs = time.monotonic() - t0
        say(
            f"wrote {written / 1e9:.2f} GB in {secs / 60:.1f} min "
            f"({written / max(secs, 0.1) / 1e6:.0f} MB/s); sha256 matches"
        )

    def _verify(
        self,
        job: dict[str, Any],
        src: dict[str, Any],
        path: str,
        say: Callable[[str], None],
        save: Callable[[], None],
    ) -> None:
        size = src["image_size"]
        h = hashlib.sha256()
        done = 0
        last = 0.0
        with open(path, "rb", buffering=0) as fh:
            # Read the disk, not what is still cached from writing it.
            with contextlib.suppress(OSError, AttributeError):
                os.posix_fadvise(fh.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            while done < size:
                if self._stopping.is_set():
                    raise _Stopped
                data = fh.read(min(WRITE_BLOCK, size - done))
                if not data:
                    break
                h.update(data)
                done += len(data)
                now = time.monotonic()
                if now - last >= 2:
                    last = now
                    job["verified"] = done
                    save()
        job["verified"] = done
        if done != size or h.hexdigest() != src["sha256"]:
            _spoil(path)
            raise HelperError(
                "failed",
                "reading the disk back gave different data: the card or reader "
                "may be faulty (its start was wiped so it won't boot)",
            )
        say("read back and verified")

    def _customise(
        self,
        job: dict[str, Any],
        path: str,
        mounter: Mounter,
        say: Callable[[str], None],
    ) -> None:
        mounter.reread(path)
        boot_dev = partition_path(path, 1)
        root_dev = partition_path(path, 2)
        with (
            mounter.mounted(root_dev, readonly=True) as root,
            mounter.mounted(boot_dev) as boot,
        ):
            if boot is None:
                raise HelperError(
                    "failed", f"cannot mount the boot partition {boot_dev}"
                )
            fmt = job.get("init_format") or detect_init_format(boot, root)
            spec = job["customise"].get(fmt) if fmt else None
            if spec is None:
                raise HelperError(
                    "failed",
                    "the image was written, but pimon doesn't know how this image "
                    "takes first-boot settings (not Raspberry Pi OS?); "
                    "set it up by hand",
                )
            edits = job["customise"].get("boot_edits")
            if edits:
                changed = apply_boot_edits(boot, edits)
                say(f"profile {edits['name']}: changed {', '.join(changed)}")
            done = apply_boot_files(boot, spec["files"], spec.get("cmdline_append"))
            say(f"first-boot setup ({fmt}): wrote {', '.join(done)}")


class _Stopped(Exception):
    pass


def _write_all(fd: int, data: bytearray) -> int:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]
    return len(data)


def _spoil(path: str) -> None:
    """Zero the first MiB (partition table, boot sector) of a bad write."""
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_WRONLY | os.O_CLOEXEC)
        try:
            os.write(fd, b"\0" * CHUNK)
            os.fsync(fd)
        finally:
            os.close(fd)


class Mounter:
    """Partition re-read and temporary mounts (root only; tests substitute)."""

    def __init__(self, runner: Runner) -> None:
        self._run = runner

    def reread(self, disk: str) -> None:
        self._run(["blockdev", "--rereadpt", disk], 60.0)
        self._run(["udevadm", "settle", "--timeout=30"], 40.0)

    @contextlib.contextmanager
    def mounted(self, dev: str, readonly: bool = False) -> Any:
        if not Path(dev).exists():
            yield None
            return
        target = Path(tempfile.mkdtemp(prefix="pimon-image-"))
        opts = ["-o", "ro,noload" if readonly else "rw"]
        proc = self._run(["mount", *opts, dev, str(target)], 60.0)
        if proc.returncode != 0 and readonly:
            proc = self._run(["mount", "-o", "ro", dev, str(target)], 60.0)
        if proc.returncode != 0:
            target.rmdir()
            yield None
            return
        try:
            yield target
        finally:
            self._run(["sync"], 120.0)
            self._run(["umount", str(target)], 120.0)
            with contextlib.suppress(OSError):
                target.rmdir()


def main(argv: list[str] | None = None) -> int:
    from pimon.helper.ops import run_command

    parser = argparse.ArgumentParser(
        prog="pimon-image", description="pimon disk image write job"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    cfg = HelperConfig.load(args.config)
    if not cfg.imaging.enabled:
        log.error("image writing is disabled in %s", args.config)
        return 2
    return ImageWriter(cfg.imaging, run_command, args.config).run_job()


if __name__ == "__main__":
    sys.exit(main())
