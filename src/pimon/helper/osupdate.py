"""Operating-system updates (apt) for the node, driven from the dashboard.

Like deploys, the work runs as a transient systemd unit (`pimon-os.service`):
an upgrade can restart pimon-agent and pimon-hub (needrestart, python
packages) and takes minutes, and the helper's own unit is sandboxed read-only.

* `refresh`: `apt-get update`, then a dry run of the upgrade, saved as the plan
  the dashboard shows.
* `upgrade`: repair any interrupted dpkg run, upgrade non-interactively
  (keeping locally modified config files), then save a fresh plan.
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
ACTIONS = ("refresh", "upgrade")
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
            "job": _read_json(self.state_file),
            "plan": _read_json(self.plan_file),
            "log": self._log_tail(),
        }

    def start(self, action: Any) -> dict[str, Any]:
        if action not in ACTIONS:
            raise HelperError("invalid", f"action must be one of {', '.join(ACTIONS)}")
        if self.running():
            raise HelperError("conflict", "an OS update job is already running")
        if self._active(DEPLOY_UNIT):
            raise HelperError("conflict", "a pimon deploy is running; try again after")
        job = {
            "action": action,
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

    def run_job(self, action: str) -> int:
        """Runs inside pimon-os.service as root. Returns an exit code."""
        job = _read_json(self.state_file) or {"action": action, "started": _now()}
        job.update(action=action, status="running", error=None)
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
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    cfg = HelperConfig.load(args.config)
    if not cfg.os_updates.enabled:
        log.error("os_updates is disabled in %s", args.config)
        return 2
    with contextlib.suppress(KeyboardInterrupt):
        return OsUpdater(cfg.os_updates, run_command, args.config).run_job(args.action)
    return 1


if __name__ == "__main__":
    sys.exit(main())
