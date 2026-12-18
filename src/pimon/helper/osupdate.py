"""Operating-system updates (apt) for the node, driven from the dashboard.

Like deploys, the work runs as a transient systemd unit (`pimon-os.service`):
an upgrade can restart pimon-agent and pimon-hub (needrestart, python
packages) and takes minutes, and the helper's own unit is sandboxed read-only.

* `refresh`: `apt-get update`, then a dry run of the upgrade, saved as the plan
  the dashboard shows.
* `upgrade`: repair any interrupted dpkg run, upgrade non-interactively
  (keeping locally modified config files), then save a fresh plan.
* `restart`: restart services still running code (libraries or binaries) that
  an upgrade replaced on disk, as found by `find_stale`.
* `reboot`: scheduled a few seconds out so the response gets back first.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import platform
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig, OsUpdateConfig
from pimon.helper.deploy import LOG_TAIL_BYTES, _read_json, _write_json
from pimon.helper.deploy import UNIT as DEPLOY_UNIT
from pimon.helper.protocol import HelperError

log = logging.getLogger("pimon.helper.osupdate")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
UNIT = "pimon-os.service"
REBOOT_UNIT = "pimon-reboot"
# These modules import this one, so their unit names live here.
STRESS_UNIT = "pimon-stress.service"
CATALOGUE_UNIT = "pimon-catalogue.service"
KIWIX_UNIT = "pimon-kiwix.service"
ACTIONS = ("refresh", "upgrade", "restart")
PROC = Path("/proc")
# Replaced files under these count; deleted shm/memfd/tmp mappings don't.
_CODE_DIRS = ("/usr/", "/lib/", "/lib64/", "/bin/", "/sbin/", "/opt/")
_DELETED = " (deleted)"
_UNIT_RE = re.compile(r"^[A-Za-z0-9@._:\\-]+\.(service|scope)$")
# Restarting these live does more harm than the stale code: they need a
# reboot (or a fresh login) instead.
_NO_RESTART = (
    (re.compile(r"^dbus(-broker)?\.service$"), "the D-Bus bus; reboot instead"),
    (re.compile(r"^user@\d+\.service$"), "a user's session manager; log out and in"),
    (re.compile(r"getty@"), "a login console; reboot instead"),
    (
        re.compile(r"^pimon-(helper@.*|deploy|os)\.service$"),
        "a pimon job; it ends by itself",
    ),
)
# Restarted last, so the job's log shows everything else first.
_LAST = ("pimon-agent.service", "pimon-hub.service")
REBOOT_REQUIRED = Path("/run/reboot-required")
REBOOT_PKGS = Path("/run/reboot-required.pkgs")
OS_RELEASE = Path("/etc/os-release")
APT_LISTS = Path("/var/lib/apt/lists")
MAX_PACKAGES = 500

APT_ENV = {
    "DEBIAN_FRONTEND": "noninteractive",
    "APT_LISTCHANGES_FRONTEND": "none",
    # needrestart: restart affected services itself instead of prompting.
    "NEEDRESTART_MODE": "a",
    "LANG": "C.UTF-8",
}
APT_OPTS = [
    "-o",
    "DPkg::Lock::Timeout=300",
    "-o",
    "Dpkg::Options::=--force-confdef",
    "-o",
    "Dpkg::Options::=--force-confold",
]

_INST = re.compile(r"^Inst (\S+)(?: \[([^\]]+)\])? \((\S+)")
_REMV = re.compile(r"^Remv (\S+)(?: \[([^\]]+)\])?")
_KERNELISH = re.compile(
    r"^(linux-image|raspberrypi-kernel|raspi-firmware|raspberrypi-bootloader"
    r"|rpi-eeprom|firmware-|libc6$|systemd$)"
)


def _now() -> float:
    return time.time()


def parse_apt_simulation(text: str) -> dict[str, Any]:
    """Parse `apt-get -s (full-)upgrade` output into a plan."""
    upgrade: list[dict[str, str]] = []
    install: list[dict[str, str]] = []
    remove: list[dict[str, str]] = []
    kept: list[str] = []
    summary = ""
    in_kept = False
    for line in text.splitlines():
        if in_kept:
            if line.startswith(" "):
                kept.extend(line.split())
                continue
            in_kept = False
        if line.startswith("The following packages have been kept back"):
            in_kept = True
        elif m := _INST.match(line):
            name, old, new = m.groups()
            if old:
                upgrade.append({"name": name, "from": old, "to": new})
            else:
                install.append({"name": name, "to": new})
        elif m := _REMV.match(line):
            remove.append({"name": m.group(1), "from": m.group(2) or ""})
        elif re.match(r"^\d+ upgraded, ", line):
            summary = line.strip()
    names = [p["name"] for p in upgrade + install]
    return {
        "upgrade": upgrade[:MAX_PACKAGES],
        "install": install[:MAX_PACKAGES],
        "remove": remove[:MAX_PACKAGES],
        "kept_back": kept[:MAX_PACKAGES],
        "summary": summary,
        "count": len(upgrade) + len(install) + len(remove),
        "kernel_or_firmware": sorted(n for n in names if _KERNELISH.match(n)),
    }


def _unit_of(pid_dir: Path) -> str:
    """System unit a process belongs to, from its cgroup path.

    Only units under system.slice (and PID 1's init.scope) are system units;
    anything under user.slice is a login session or a per-user service that
    a system-wide `systemctl restart` must not touch: those come back as
    "user:<leaf>".
    """
    try:
        text = (pid_dir / "cgroup").read_text()
    except OSError:
        return ""
    for line in text.splitlines():
        if line.startswith("0::"):
            path = line[3:].rstrip("/")
            # The innermost .service/.scope, not the leaf: a unit may place
            # its processes in sub-cgroups (systemd-udevd.service/udev).
            parts = path.split("/")
            unit = next(
                (c for c in reversed(parts) if c.endswith((".service", ".scope"))),
                parts[-1],
            )
            if path == "/init.scope" or path.startswith("/system.slice/"):
                return unit
            return f"user:{unit}" if unit else ""
    return ""


def _restart_note(unit: str) -> str | None:
    """Why a unit is not offered for restart, or None if it is."""
    if unit == "init.scope":
        return None  # systemd itself: `systemctl daemon-reexec`
    if unit.startswith("user:") or not unit.endswith(".service"):
        return "a login session or user process; log out and in, or reboot"
    for pattern, why in _NO_RESTART:
        if pattern.search(unit):
            return why
    return None


def find_stale(proc: Path | None = None) -> list[dict[str, Any]]:
    """Processes still running code that has since been replaced on disk.

    After an upgrade, a running process keeps the old library mapped; the
    kernel marks the mapping "(deleted)". Grouped by systemd unit.
    """
    proc = proc or PROC
    units: dict[str, dict[str, Any]] = {}
    try:
        pid_dirs = [d for d in proc.iterdir() if d.name.isdigit()]
    except OSError:
        return []
    for pid_dir in pid_dirs:
        try:
            maps = (pid_dir / "maps").read_text(errors="replace")
        except OSError:
            continue  # gone, or a kernel thread
        files = set()
        for line in maps.splitlines():
            if not line.endswith(_DELETED):
                continue
            fields = line.split(None, 5)
            # Executable mappings only: libraries and binaries, not data files
            # such as a replaced locale archive or gschemas.compiled.
            if len(fields) == 6 and "x" in fields[1]:
                path = fields[5][: -len(_DELETED)]
                if path.startswith(_CODE_DIRS):
                    files.add(path)
        if not files:
            continue
        unit = _unit_of(pid_dir) or "unknown"
        try:
            comm = (pid_dir / "comm").read_text().strip()
        except OSError:
            comm = "?"
        entry = units.setdefault(
            unit, {"unit": unit, "pids": [], "commands": [], "files": set()}
        )
        entry["pids"].append(int(pid_dir.name))
        if comm not in entry["commands"]:
            entry["commands"].append(comm)
        entry["files"].update(files)
    out = []
    for unit, entry in units.items():
        note = _restart_note(unit)
        out.append(
            {
                "unit": unit,
                "pids": sorted(entry["pids"])[:50],
                "commands": entry["commands"][:20],
                "files": sorted(Path(f).name for f in entry["files"])[:20],
                "restartable": note is None,
                "note": note,
            }
        )
    out.sort(key=lambda e: (not e["restartable"], e["unit"]))
    return out


def _restart_order(units: list[str]) -> list[str]:
    first = [u for u in units if u == "init.scope"]
    last = [u for u in _LAST if u in units]
    middle = sorted(u for u in units if u not in first and u not in last)
    return first + middle + last


def _os_name() -> str:
    try:
        for line in OS_RELEASE.read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.system()


class OsUpdater:
    def __init__(
        self,
        cfg: OsUpdateConfig,
        runner: Runner,
        config_path: Path = DEFAULT_CONFIG_PATH,
    ) -> None:
        self.cfg = cfg
        self._run_cmd = runner
        self.config_path = config_path

    # ------------------------------------------------------------ plumbing

    @property
    def state_file(self) -> Path:
        return self.cfg.state_dir / "state.json"

    @property
    def plan_file(self) -> Path:
        return self.cfg.state_dir / "plan.json"

    @property
    def log_file(self) -> Path:
        return self.cfg.state_dir / "os.log"

    def _run(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._run_cmd(cmd, timeout)
        except FileNotFoundError as exc:
            raise HelperError("failed", f"command not found: {cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise HelperError("timeout", f"{cmd[0]} timed out") from exc

    def _active(self, unit: str) -> bool:
        proc = self._run(["systemctl", "is-active", unit], 10.0)
        return proc.stdout.strip() in ("active", "activating", "reloading")

    def running(self) -> bool:
        return self._active(UNIT)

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

    @staticmethod
    def _lists_updated() -> float | None:
        try:
            return max(
                (p.stat().st_mtime for p in APT_LISTS.iterdir() if p.is_file()),
                default=None,
            )
        except OSError:
            return None

    @staticmethod
    def _reboot_required() -> dict[str, Any]:
        if not REBOOT_REQUIRED.exists():
            return {"required": False, "packages": []}
        try:
            pkgs = sorted(set(REBOOT_PKGS.read_text().split()))
        except OSError:
            pkgs = []
        return {"required": True, "packages": pkgs}

    # ------------------------------------------------------------ helper ops

    def status(self) -> dict[str, Any]:
        try:
            with open("/proc/uptime") as fh:
                booted = _now() - float(fh.read().split()[0])
        except (OSError, ValueError):
            booted = None
        return {
            "configured": True,
            "mode": self.cfg.mode,
            "allow_reboot": self.cfg.allow_reboot,
            "os": _os_name(),
            "kernel": platform.release(),
            "booted": booted,
            "lists_updated": self._lists_updated(),
            "reboot": self._reboot_required(),
            "running": self.running(),
            "rebooting": self._active(f"{REBOOT_UNIT}.timer"),
            "stale": find_stale(),
            "job": _read_json(self.state_file),
            "plan": _read_json(self.plan_file),
            "log": self._log_tail(),
        }

    def _check_units(self, units: Any) -> list[str]:
        """Only units currently found running stale code may be restarted."""
        if (
            not isinstance(units, list)
            or not units
            or len(units) > 100
            or not all(isinstance(u, str) and _UNIT_RE.match(u) for u in units)
        ):
            raise HelperError("invalid", "units must be a list of systemd unit names")
        stale = {e["unit"]: e for e in find_stale()}
        for unit in units:
            entry = stale.get(unit)
            if entry is None:
                raise HelperError(
                    "invalid", f"{unit} is not running outdated code (any more)"
                )
            if not entry["restartable"]:
                raise HelperError(
                    "invalid", f"{unit} is not restarted here: {entry['note']}"
                )
        return _restart_order(list(dict.fromkeys(units)))

    def start(self, action: Any, units: Any = None) -> dict[str, Any]:
        if action not in ACTIONS:
            raise HelperError("invalid", f"action must be one of {', '.join(ACTIONS)}")
        if action == "restart":
            units = self._check_units(units)
        if self.running():
            raise HelperError("conflict", "an OS update job is already running")
        if self._active(DEPLOY_UNIT):
            raise HelperError("conflict", "a pimon deploy is running; try again after")
        if self._active(STRESS_UNIT):
            raise HelperError("conflict", "a stress test is running; stop it first")
        if self._active(CATALOGUE_UNIT):
            raise HelperError(
                "conflict", "a catalogue install or removal is running; wait for it"
            )
        job = {
            "action": action,
            **({"units": units} if action == "restart" else {}),
            "status": "starting",
            "step": "launching",
            "started": _now(),
        }
        _write_json(self.state_file, job)
        cmd = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            f"--description=pimon OS {action}",
            "--property=RuntimeMaxSec=7200",
            "--",
            sys.executable,
            "-m",
            "pimon.helper.osupdate",
            "--config",
            str(self.config_path),
            "--action",
            action,
            *(["--units", ",".join(units)] if action == "restart" else []),
        ]
        proc = self._run(cmd, 30.0)
        if proc.returncode != 0:
            job.update(
                status="failed", error="could not start the job", finished=_now()
            )
            _write_json(self.state_file, job)
            raise HelperError(
                "failed",
                f"could not start the OS {action} job",
                {"output": (proc.stderr or proc.stdout).strip()},
            )
        log.info("OS %s started (%s)", action, UNIT)
        return job

    def reboot(self) -> dict[str, Any]:
        if not self.cfg.allow_reboot:
            raise HelperError("forbidden", "reboots are disabled in helper.yaml")
        if self.running():
            raise HelperError("conflict", "an OS update job is running; wait for it")
        if self._active(DEPLOY_UNIT):
            raise HelperError("conflict", "a pimon deploy is running; wait for it")
        if self._active(STRESS_UNIT):
            raise HelperError("conflict", "a stress test is running; stop it first")
        if self._active(CATALOGUE_UNIT):
            raise HelperError(
                "conflict", "a catalogue install or removal is running; wait for it"
            )
        if self._active(f"{REBOOT_UNIT}.timer"):
            raise HelperError("conflict", "a reboot is already scheduled")
        proc = self._run(
            [
                "systemd-run",
                f"--unit={REBOOT_UNIT}",
                "--on-active=5",
                "--collect",
                "--quiet",
                "--description=pimon reboot",
                "systemctl",
                "reboot",
            ],
            30.0,
        )
        if proc.returncode != 0:
            raise HelperError(
                "failed",
                "could not schedule the reboot",
                {"output": (proc.stderr or proc.stdout).strip()},
            )
        log.warning("reboot scheduled in 5 s")
        return {"rebooting": True, "in_seconds": 5}

    # ------------------------------------------------------------ the job

    def _run_restart(self, job: dict[str, Any], units: list[str]) -> int:
        """Restart each unit in turn; keep going past failures, report them."""
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        failed: list[str] = []
        with self.log_file.open("w") as logfh:

            def say(msg: str) -> None:
                logfh.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
                logfh.flush()

            for unit in units:
                job["step"] = f"restart {unit}"
                _write_json(self.state_file, job)
                say(f"== {job['step']}")
                cmd = (
                    ["systemctl", "daemon-reexec"]
                    if unit == "init.scope"
                    else ["systemctl", "restart", unit]
                )
                try:
                    rc = self._exec(cmd, logfh, 300)
                except subprocess.TimeoutExpired:
                    rc = -1
                if rc != 0:
                    failed.append(unit)
                    say(f"{unit}: restart failed (exit {rc})")
                    self._exec(
                        ["systemctl", "status", "--no-pager", "--lines=10", unit],
                        logfh,
                        30,
                    )
            left = [e["unit"] for e in find_stale() if e["restartable"]]
            if left:
                say("still running outdated code: " + ", ".join(left))
            if failed:
                job.update(
                    status="failed",
                    error="restart failed: " + ", ".join(failed),
                    finished=_now(),
                )
                say(f"FAILED: {job['error']}")
            else:
                job.update(status="success", step="done", finished=_now())
                say(f"restarted {len(units)} unit(s)")
            _write_json(self.state_file, job)
        return 1 if failed else 0

    def _exec(self, cmd: list[str], logfh: IO[str], timeout: float) -> int:
        proc = subprocess.run(
            cmd,
            stdout=logfh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env={**os.environ, **APT_ENV},
            timeout=timeout,
            check=False,
        )
        return proc.returncode

    def _capture(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env={**os.environ, **APT_ENV},
            timeout=timeout,
            check=False,
        )

    def _simulate(self) -> dict[str, Any]:
        proc = self._capture(
            ["apt-get", "-s", "-o", "Debug::NoLocking=1", self.cfg.mode], 300
        )
        if proc.returncode != 0:
            raise HelperError(
                "failed",
                f"apt-get -s {self.cfg.mode} exited {proc.returncode}",
                {"output": (proc.stderr or proc.stdout).strip()[-4000:]},
            )
        plan = parse_apt_simulation(proc.stdout)
        plan.update(checked_at=_now(), mode=self.cfg.mode)
        _write_json(self.plan_file, plan)
        return plan

    def run_job(self, action: str, units: list[str] | None = None) -> int:
        """Runs inside pimon-os.service as root. Returns an exit code."""
        job = _read_json(self.state_file) or {"action": action, "started": _now()}
        job.update(action=action, status="running", error=None)
        if action == "restart":
            return self._run_restart(job, _restart_order(units or []))
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.log_file.open("w") as logfh:

            def say(msg: str) -> None:
                logfh.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
                logfh.flush()

            def step(name: str, cmd: list[str] | None = None, t: float = 600) -> None:
                job["step"] = name
                _write_json(self.state_file, job)
                say(f"== {name}")
                if cmd is not None:
                    rc = self._exec(cmd, logfh, t)
                    if rc != 0:
                        raise HelperError("failed", f"{name} exited {rc}")

            try:
                if action == "refresh":
                    step("apt-get update", ["apt-get", *APT_OPTS, "update"], 600)
                else:
                    step("dpkg --configure -a", ["dpkg", "--configure", "-a"], 1800)
                    step(
                        f"apt-get {self.cfg.mode}",
                        ["apt-get", "-y", *APT_OPTS, self.cfg.mode],
                        5400,
                    )
                step("preview remaining updates")
                plan = self._simulate()
                say(plan["summary"] or f"{plan['count']} package change(s) pending")
                reboot = self._reboot_required()
                job["reboot_required"] = reboot["required"]
                if reboot["required"]:
                    say("a reboot is required: " + " ".join(reboot["packages"]))
                job.update(status="success", step="done", finished=_now())
                _write_json(self.state_file, job)
                say(f"{action} finished")
                return 0
            except HelperError as exc:
                if exc.detail.get("output"):
                    say(exc.detail["output"])
                say(f"FAILED: {exc.message}")
                job.update(status="failed", error=exc.message, finished=_now())
                _write_json(self.state_file, job)
                return 1
            except Exception as exc:  # noqa: BLE001 - always record the outcome
                say(f"FAILED: unexpected error: {exc!r}")
                job.update(
                    status="failed", error=f"unexpected error: {exc}", finished=_now()
                )
                _write_json(self.state_file, job)
                return 1


def main(argv: list[str] | None = None) -> int:
    from pimon.helper.ops import run_command

    parser = argparse.ArgumentParser(prog="pimon-os", description="pimon OS update job")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--action", required=True, choices=ACTIONS)
    parser.add_argument("--units", default="", help="comma-separated, for restart")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    cfg = HelperConfig.load(args.config)
    if not cfg.os_updates.enabled:
        log.error("os_updates is disabled in %s", args.config)
        return 2
    with contextlib.suppress(KeyboardInterrupt):
        units = [u for u in args.units.split(",") if _UNIT_RE.match(u)]
        updater = OsUpdater(cfg.os_updates, run_command, args.config)
        return updater.run_job(args.action, units)
    return 1


if __name__ == "__main__":
    sys.exit(main())
