"""Wireless analysis tools, installed and removed from the dashboard.

A small companion to the Kismet card: it manages a fixed set of Debian
packages used for wireless capture and analysis on this node —

* tcpdump, tshark   — passive capture and packet analysis (diagnostic);
* aircrack-ng       — WPA/WEP analysis and offline passphrase auditing;
* hcxdumptool       — WPA handshake / PMKID capture;
* hcxtools          — convert captures to hashcat-crackable formats.

The aircrack-ng / hcx* tools are dual-use: legitimate for assessing the
security of networks you operate, which is this node's purpose. The card only
adds, updates and removes the packages and reports what is present; running
them (capture, audit) is layered on top and shares the adapter with Kismet's
claim model so only one tool owns monitor mode at a time.

Work runs as a transient systemd unit (`pimon-wtools.service`) launched with
systemd-run, writing step and log to a JSON state file the dashboard polls —
the same shape as the Kismet install job.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig, WToolsConfig
from pimon.helper.protocol import HelperError

log = logging.getLogger("pimon.helper.wtools")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
UNIT = "pimon-wtools.service"
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_MAX_LOG = 8000
_ENV = {"PATH": _PATH, "LANG": "C.UTF-8"}


@dataclass(frozen=True)
class Tool:
    key: str
    package: str  # apt package name
    binary: str  # a binary it installs, to detect presence and version
    label: str
    dual_use: bool
    description: str


# The fixed catalogue. Keys are what the API accepts; nothing else installs.
TOOLS: tuple[Tool, ...] = (
    Tool("tcpdump", "tcpdump", "tcpdump", "tcpdump", False,
         "Raw packet capture"),
    Tool("tshark", "tshark", "tshark", "tshark", False,
         "Wireshark's CLI for capture and analysis"),
    Tool("aircrack-ng", "aircrack-ng", "aircrack-ng", "aircrack-ng suite", True,
         "WPA/WEP analysis and offline passphrase auditing"),
    Tool("hcxdumptool", "hcxdumptool", "hcxdumptool", "hcxdumptool", True,
         "WPA handshake / PMKID capture"),
    Tool("hcxtools", "hcxtools", "hcxpcapngtool", "hcxtools", True,
         "Convert captures to hashcat-crackable formats"),
    Tool("gpsd", "gpsd", "gpsd", "gpsd", False,
         "GPS daemon — feeds a USB GPS to Kismet so the map can plot on the ground"),
)  # fmt: skip
_BY_KEY = {t.key: t for t in TOOLS}


def _now() -> float:
    return time.time()


class WToolsController:
    def __init__(
        self,
        cfg: WToolsConfig,
        runner: Runner,
        config_path: Path = DEFAULT_CONFIG_PATH,
        which: Callable[[str], str | None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._run = runner
        self.config_path = config_path
        self._which = which or (lambda name: shutil.which(name, path=_PATH))

    # ------------------------------------------------------------ status

    @property
    def _job_file(self) -> Path:
        return self.cfg.state_dir / "job.json"

    def _active(self, unit: str) -> bool:
        try:
            proc = self._run(["systemctl", "is-active", unit], 10.0)
        except (FileNotFoundError, subprocess.SubprocessError):
            return False
        return proc.stdout.strip() in ("active", "activating")

    def _version(self, tool: Tool) -> str | None:
        path = self._which(tool.binary)
        if not path:
            return None
        for flag in ("--version", "-v"):
            try:
                proc = self._run([path, flag], 10.0)
            except (FileNotFoundError, subprocess.SubprocessError):
                return "installed"
            text = (proc.stdout or proc.stderr or "").strip()
            if text:
                return text.splitlines()[0][:80]
        return "installed"

    def _job_status(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self._job_file.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        data["running"] = self._active(UNIT)
        return data

    def status(self) -> dict[str, Any]:
        tools = []
        for t in TOOLS:
            present = self._which(t.binary)
            tools.append(
                {
                    "key": t.key,
                    "package": t.package,
                    "label": t.label,
                    "description": t.description,
                    "dual_use": t.dual_use,
                    "installed": bool(present),
                    "version": self._version(t) if present else None,
                }
            )
        return {
            "configured": True,
            "can_manage": bool(self._which("apt-get")),
            "tools": tools,
            "job": self._job_status(),
        }

    # ------------------------------------------------------------ manage

    def _check_keys(self, keys: Any) -> list[str]:
        if not isinstance(keys, list) or not keys:
            raise HelperError("invalid", "tools must be a non-empty list")
        out: list[str] = []
        for k in keys:
            if k not in _BY_KEY:
                raise HelperError("invalid", f"unknown tool {k!r}")
            if k not in out:
                out.append(k)
        return out

    def install(self, keys: Any) -> dict[str, Any]:
        return self._launch("install", self._check_keys(keys))

    def remove(self, keys: Any) -> dict[str, Any]:
        return self._launch("remove", self._check_keys(keys))

    def _launch(self, action: str, keys: list[str]) -> dict[str, Any]:
        if not self.cfg.enabled:
            raise HelperError("forbidden", "wireless tools are disabled in helper.yaml")
        if not self._which("apt-get"):
            raise HelperError("failed", "apt-get is not available on this node")
        if self._active(UNIT):
            raise HelperError("conflict", "a tools job is already running")
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        job = {
            "action": action,
            "tools": keys,
            "status": "running",
            "step": "starting",
            "started": _now(),
            "log": "",
        }
        self._job_file.write_text(json.dumps(job, indent=1))
        cmd = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            f"--description=pimon wireless tools ({action})",
            "--property=RuntimeMaxSec=1800",
            "--",
            sys.executable,
            "-m",
            "pimon.helper.wtools",
            "run-job",
            "--config",
            str(self.config_path),
        ]
        try:
            proc = self._run(cmd, 30.0)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            raise HelperError("failed", f"could not start the job: {exc}") from exc
        if proc.returncode != 0:
            job.update(status="failed", step="done", error="could not launch the job",
                       finished=_now())  # fmt: skip
            self._job_file.write_text(json.dumps(job, indent=1))
            raise HelperError(
                "failed", f"could not start the tools {action}",
                {"output": (proc.stderr or proc.stdout).strip()},
            )  # fmt: skip
        log.info("wireless tools %s started: %s", action, ", ".join(keys))
        return self._job_status() or job

    # ------------------------------------------------------------ job body

    def run_job(self) -> int:
        """The transient unit: apt-install or -remove the requested packages."""
        job = self._job_status() or {}
        action = job.get("action")
        keys = job.get("tools") or []
        tools = [_BY_KEY[k] for k in keys if k in _BY_KEY]
        packages = [t.package for t in tools]
        lines: list[str] = []

        def step(name: str, cmd: Sequence[str], timeout: float,
                 shell_in: str | None = None) -> bool:  # fmt: skip
            job["step"] = name
            self._job_file.write_text(json.dumps(job, indent=1))
            lines.append(f"$ {' '.join(cmd)}")
            try:
                proc = subprocess.run(
                    list(cmd), capture_output=True, text=True, timeout=timeout,
                    input=shell_in, env={**_ENV, "DEBIAN_FRONTEND": "noninteractive"},
                    check=False,
                )  # fmt: skip
            except (OSError, subprocess.SubprocessError) as exc:
                lines.append(f"! {exc}")
                ok = False
            else:
                out = (proc.stdout + proc.stderr).strip()
                if out:
                    lines.append(out)
                ok = proc.returncode == 0
            job["log"] = "\n".join(lines)[-_MAX_LOG:]
            self._job_file.write_text(json.dumps(job, indent=1))
            return ok

        if not packages:
            return self._finish(job, lines, False, "no valid tools requested")

        if action == "remove":
            if not step("apt remove", ["apt-get", "remove", "-y", *packages], 600):
                return self._finish(job, lines, False, "apt-get remove failed")
            return self._finish(job, lines, True, None)

        # Install. tshark's package asks (debconf) whether non-root users may
        # capture; we run captures as root, so preseed it and never prompt.
        if any(t.key == "tshark" for t in tools):
            preseed = "wireshark-common wireshark-common/install-setuid boolean false\n"
            subprocess.run(
                ["debconf-set-selections"],
                input=preseed,
                text=True, capture_output=True, timeout=30, check=False,
            )  # fmt: skip
        # Best-effort refresh; don't fail the job if a mirror is briefly down.
        if not step("apt update", ["apt-get", "update", "-y"], 300):
            lines.append("! apt-get update failed; trying the install anyway")
            job["log"] = "\n".join(lines)[-_MAX_LOG:]
            self._job_file.write_text(json.dumps(job, indent=1))
        if not step(
            "apt install",
            ["apt-get", "install", "-y", "--no-install-recommends", *packages],
            1200,
        ):
            return self._finish(job, lines, False, "apt-get install failed")
        return self._finish(job, lines, True, None)

    def _finish(
        self, job: dict[str, Any], lines: list[str], ok: bool, error: str | None
    ) -> int:
        job.update(
            status="success" if ok else "failed",
            step="done",
            error=error,
            finished=_now(),
            log="\n".join(lines)[-_MAX_LOG:],
        )
        self._job_file.write_text(json.dumps(job, indent=1))
        log.info("wireless tools job %s", job["status"])
        return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pimon.helper.wtools")
    parser.add_argument("command", choices=["status", "run-job"])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    from pimon.common import ConfigError
    from pimon.helper.ops import run_command

    try:
        cfg = HelperConfig.load(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    ctl = WToolsController(cfg.wtools, run_command, config_path=args.config)
    if args.command == "run-job":
        return ctl.run_job()
    json.dump(ctl.status(), sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
