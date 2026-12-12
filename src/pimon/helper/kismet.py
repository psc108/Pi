"""Kismet wireless capture, started and stopped from the dashboard.

Kismet is a long-running capture server with its own web UI. pimon:

* owns a radio for it: `wifi.claim_for_capture` frees the adapter (down its
  pimon connections, stop NetworkManager touching it) without wiping its
  saved Wi-Fi roles; on stop, `wifi.release_capture` hands it back. While a
  capture runs, the Wi-Fi card refuses that radio.
* launches Kismet as a transient unit (`pimon-kismet.service`) so there is no
  always-on daemon, writing the source into `kismet_site.conf` first.
* keeps Kismet on loopback. The hub's NGINX front door proxies the path
  prefix to it behind Authelia (admins only); the dashboard shows it in a
  frame. Kismet's own first-run sets its web login once.

Kismet puts the interface into monitor mode and hops channels itself (it owns
the adapter): the dashboard offers all channels, one band, or a channel lock.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import pwd
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig, KismetConfig
from pimon.helper.protocol import HelperError

if TYPE_CHECKING:
    from pimon.helper.wifi import Wifi

log = logging.getLogger("pimon.helper.kismet")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
UNIT = "pimon-kismet.service"
INSTALL_UNIT = "pimon-kismet-install.service"
_RADIO_RE = re.compile(r"^[0-9a-f]{12}$")
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_MAX_LOG = 8000
_ENV = {"PATH": _PATH, "LANG": "C.UTF-8"}

# Kismet's own apt repo (the distro's build lags). Its Debian repos carry only
# these architectures; 32-bit Raspberry Pi OS (armhf) has no build.
KEYRING = Path("/usr/share/keyrings/kismet-archive-keyring.gpg")
KEY_URL = "https://www.kismetwireless.net/repos/kismet-release.gpg.key"
REPO_BASE = "https://www.kismetwireless.net/repos/apt/release"
SOURCES_LIST = Path("/etc/apt/sources.list.d/kismet.list")
SUPPORTED_ARCH = ("amd64", "arm64")
OS_RELEASE = Path("/etc/os-release")


def _now() -> float:
    return time.time()


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host or "127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


def _os_codename(path: Path | None = None) -> str | None:
    try:
        text = (path or OS_RELEASE).read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VERSION_CODENAME="):
            return line.split("=", 1)[1].strip().strip('"') or None
    return None


class KismetController:
    def __init__(
        self,
        cfg: KismetConfig,
        runner: Runner,
        config_path: Path = DEFAULT_CONFIG_PATH,
        wifi: Wifi | None = None,
        which: Callable[[str], str | None] | None = None,
    ) -> None:
        self.cfg = cfg
        self._run = runner
        self.config_path = config_path
        self.wifi = wifi
        self._which = which or (lambda name: shutil.which(name, path=_PATH))
        self.claim_file = cfg.state_dir / "claim.json"
        # Injectable so tests need not sleep or open real sockets.
        self._sleep: Callable[[float], None] = time.sleep
        self._probe: Callable[[str, int], bool] = _port_open
        # The radio a packet capture holds, so Kismet never fights it for the
        # adapter (set by the helper; see ops.py).
        self.capture_busy: Callable[[], str | None] = lambda: None

    # ------------------------------------------------------------ claim

    def claimed_radio(self) -> str | None:
        """The radio id Kismet has taken over, or None. Only while it runs."""
        try:
            claim = json.loads(self.claim_file.read_text())
        except (OSError, ValueError):
            return None
        rid = claim.get("radio") if isinstance(claim, dict) else None
        if not isinstance(rid, str) or not self._active(UNIT):
            return None
        return rid

    def _read_claim(self) -> dict[str, Any]:
        try:
            data = json.loads(self.claim_file.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_claim(self, claim: dict[str, Any] | None) -> None:
        if claim is None:
            self.claim_file.unlink(missing_ok=True)
            return
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.claim_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(claim, indent=1))
        tmp.replace(self.claim_file)

    # ------------------------------------------------------------ systemd

    def _active(self, unit: str) -> bool:
        try:
            proc = self._run(["systemctl", "is-active", unit], 10.0)
        except (FileNotFoundError, subprocess.SubprocessError):
            return False
        return proc.stdout.strip() in ("active", "activating")

    def _journal(self) -> str:
        try:
            proc = self._run(
                ["journalctl", "-u", UNIT, "-n", "40", "--no-pager", "-o", "cat"],
                15.0,
            )
        except (FileNotFoundError, subprocess.SubprocessError):
            return ""
        text = (proc.stdout or proc.stderr or "").strip()
        return text if len(text) <= _MAX_LOG else "…" + text[-_MAX_LOG:]

    # ------------------------------------------------------------ status

    def status(self) -> dict[str, Any]:
        kismet = self._which("kismet")
        running = self._active(UNIT)
        claim = self._read_claim() if running else {}
        version = None
        if kismet:
            try:
                proc = self._run([kismet, "--version"], 10.0)
                m = re.search(r"Kismet\s+(\S+)", proc.stdout or proc.stderr or "")
                version = m.group(1) if m else (proc.stdout or "").strip()[:40] or None
            except (FileNotFoundError, subprocess.SubprocessError):
                version = None
        logs: list[str] = []
        with contextlib.suppress(OSError):
            logs = sorted(
                (p.name for p in self.cfg.log_dir.glob("*.kismet")), reverse=True
            )[:10]
        out: dict[str, Any] = {
            "configured": True,
            "installed": bool(kismet),
            "version": version,
            "running": running,
            "url": self.cfg.httpd_prefix + "/",
            "bind": self.cfg.bind,
            "log_dir": str(self.cfg.log_dir),
            "logs": logs,
            "capture": claim or None,
            "can_install": self._run_arch() in SUPPORTED_ARCH,
            "install": self._install_status(),
        }
        if not running and self._last_failed():
            out["error"] = self._journal()
        return out

    # ------------------------------------------------------------ install

    @property
    def _install_file(self) -> Path:
        return self.cfg.state_dir / "install.json"

    def _install_status(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self._install_file.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        data["running"] = self._active(INSTALL_UNIT)
        return data

    def _run_arch(self) -> str:
        try:
            proc = self._run(["dpkg", "--print-architecture"], 10.0)
            return proc.stdout.strip()
        except (FileNotFoundError, subprocess.SubprocessError):
            return ""

    def install(self) -> dict[str, Any]:
        if not self.cfg.enabled:
            raise HelperError("forbidden", "Kismet is disabled in helper.yaml")
        if self._which("kismet"):
            raise HelperError("conflict", "Kismet is already installed")
        if self._active(INSTALL_UNIT):
            raise HelperError("conflict", "an install is already running")
        arch = self._run_arch()
        if arch and arch not in SUPPORTED_ARCH:
            raise HelperError(
                "failed",
                f"the Kismet apt repo has no build for this architecture ({arch}); "
                "it ships amd64 and arm64 only. A 64-bit OS (arm64) is needed on "
                "the Pi, or build Kismet from source.",
            )
        codename = _os_codename()
        if not codename:
            raise HelperError(
                "failed", "could not read the OS codename (/etc/os-release)"
            )
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        job = {
            "status": "running",
            "step": "starting",
            "codename": codename,
            "arch": arch,
            "started": _now(),
            "log": "",
        }
        self._install_file.write_text(json.dumps(job, indent=1))
        cmd = [
            "systemd-run",
            f"--unit={INSTALL_UNIT}",
            "--collect",
            "--quiet",
            "--description=pimon Kismet install",
            "--property=RuntimeMaxSec=1800",
            "--",
            sys.executable,
            "-m",
            "pimon.helper.kismet",
            "install-job",
            "--config",
            str(self.config_path),
        ]
        try:
            proc = self._run(cmd, 30.0)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            raise HelperError("failed", f"could not start the install: {exc}") from exc
        if proc.returncode != 0:
            job.update(status="failed", error="could not launch the install job",
                       finished=_now())  # fmt: skip
            self._install_file.write_text(json.dumps(job, indent=1))
            raise HelperError(
                "failed", "could not start the Kismet install",
                {"output": (proc.stderr or proc.stdout).strip()},
            )  # fmt: skip
        log.info("Kismet install started (%s/%s)", codename, arch)
        return self._install_status() or job

    def run_install_job(self) -> int:
        """The transient install unit: add Kismet's apt repo and install it."""
        job = self._install_status() or {}
        codename = job.get("codename") or _os_codename() or ""
        lines: list[str] = []

        def step(
            name: str, cmd: Sequence[str], timeout: float, shell_in: str | None = None
        ) -> bool:
            job["step"] = name
            self._install_file.write_text(json.dumps(job, indent=1))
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
            self._install_file.write_text(json.dumps(job, indent=1))
            return ok

        KEYRING.unlink(missing_ok=True)
        key = subprocess.run(
            ["curl", "-fsSL", "--proto", "=https", KEY_URL],
            capture_output=True, timeout=60, check=False,
        )  # fmt: skip
        if key.returncode == 0 and key.stdout:
            dearmor = subprocess.run(
                ["gpg", "--dearmor", "-o", str(KEYRING)],
                input=key.stdout, capture_output=True, timeout=30, check=False,
            )  # fmt: skip
            KEYRING.chmod(0o644)
            ok_key = dearmor.returncode == 0
        else:
            ok_key = False
        lines.append(
            "fetched Kismet signing key"
            if ok_key
            else "! could not fetch the signing key"
        )
        if not ok_key:
            return self._finish_install(
                job, lines, False, "could not add the signing key"
            )

        SOURCES_LIST.write_text(
            f"# Written by pimon (Kismet card)\n"
            f"deb [signed-by={KEYRING}] {REPO_BASE}/{codename} {codename} main\n"
        )
        lines.append(f"wrote {SOURCES_LIST}")
        if not step("apt update", ["apt-get", "update", "-y"], 300):
            return self._finish_install(job, lines, False, "apt-get update failed")
        subprocess.run(
            ["debconf-set-selections"],
            input="kismet-core kismet-core/install-setuid boolean true\n",
            text=True, capture_output=True, timeout=30, check=False,
        )  # fmt: skip
        if not step(
            "apt install kismet",
            ["apt-get", "install", "-y", "--no-install-recommends", "kismet"],
            1200,
        ):
            return self._finish_install(
                job, lines, False, "apt-get install kismet failed"
            )
        if self.cfg.user:
            step(f"add {self.cfg.user} to the kismet group",
                 ["usermod", "-aG", "kismet", self.cfg.user], 30)  # fmt: skip
        return self._finish_install(job, lines, True, None)

    def _finish_install(
        self, job: dict[str, Any], lines: list[str], ok: bool, error: str | None
    ) -> int:
        job.update(
            status="success" if ok else "failed",
            step="done",
            error=error,
            finished=_now(),
            log="\n".join(lines)[-_MAX_LOG:],
        )
        self._install_file.write_text(json.dumps(job, indent=1))
        log.info("Kismet install %s", job["status"])
        return 0 if ok else 1

    def _last_failed(self) -> bool:
        try:
            proc = self._run(
                ["systemctl", "show", UNIT, "--property=Result,ExecMainStatus"], 10.0
            )
        except (FileNotFoundError, subprocess.SubprocessError):
            return False
        return "Result=success" not in proc.stdout and "Result=" in proc.stdout

    # ------------------------------------------------------------ config

    def render_config(self, source: str) -> str:
        host, _, port = self.cfg.bind.rpartition(":")
        return (
            "# Written by pimon (Kismet card). Edits here are replaced on each "
            "start.\n"
            f"httpd_bind_address={host}\n"
            f"httpd_port={port}\n"
            f"httpd_uri_prefix={self.cfg.httpd_prefix}\n"
            "httpd_allow_cors=false\n"
            f"log_prefix={self.cfg.log_dir}/\n"
            f"source={source}\n"
        )

    _BAND_CHANNELS = {
        "2.4": [str(c) for c in range(1, 15)],
        "5": [str(c) for c in (36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108,
                               112, 116, 120, 124, 128, 132, 136, 140, 144,
                               149, 153, 157, 161, 165)],
    }  # fmt: skip

    def _source_line(self, iface: str, request: dict[str, Any]) -> str:
        """Kismet data source line: the interface plus channel options.

        Kismet hops every supported channel by default; `channel=` locks one
        (with `channel_hop=false`), and `channels="a,b,c"` hops just that list.
        """
        opts = [f"name=pimon-{iface}"]
        mode = request.get("mode", "hop")
        if mode == "lock":
            channel = request.get("channel")
            if not isinstance(channel, int) or isinstance(channel, bool):
                raise HelperError("invalid", "a channel is needed to lock one")
            opts += [f"channel={channel}", "channel_hop=false"]
        elif mode == "band":
            band = request.get("band")
            if band not in self._BAND_CHANNELS:
                raise HelperError("invalid", "band must be 2.4 or 5 to hop one band")
            opts += [
                "channel_hop=true",
                f'channels="{",".join(self._BAND_CHANNELS[band])}"',
            ]
        else:  # hop every channel the regulatory domain allows (Kismet default)
            opts.append("channel_hop=true")
        return f"{iface}:" + ",".join(opts)

    # ------------------------------------------------------------ start/stop

    def start(self, request: dict[str, Any]) -> dict[str, Any]:
        if not self.cfg.enabled:
            raise HelperError("forbidden", "Kismet is disabled in helper.yaml")
        kismet = self._which("kismet")
        if not kismet:
            raise HelperError(
                "failed",
                "kismet is not installed on this node; install it first "
                "(deploy/install.sh --with-kismet, or the kismetwireless.net apt repo)",
            )
        if self.wifi is None:
            raise HelperError("forbidden", "Wi-Fi management is off; Kismet needs it")
        if self._active(UNIT):
            raise HelperError("conflict", "Kismet is already running; stop it first")
        if self.capture_busy():
            raise HelperError(
                "conflict", "a packet capture holds the adapter; stop it first"
            )
        rid = request.get("radio")
        if not isinstance(rid, str) or not _RADIO_RE.match(rid):
            raise HelperError("invalid", "radio must be its 12-hex-digit MAC address")
        mode = request.get("mode", "hop")
        if mode not in ("hop", "band", "lock"):
            raise HelperError("invalid", "mode must be hop, band or lock")

        run_user = self._run_user()  # validated before we touch the adapter
        claimed = self.wifi.claim_for_capture(rid)
        iface = claimed["interface"]
        source = self._source_line(iface, request)
        try:
            self._write_config(source)
            self.cfg.log_dir.mkdir(parents=True, exist_ok=True)
            if run_user:
                shutil.chown(self.cfg.log_dir, user=run_user)
        except (OSError, LookupError) as exc:
            self.wifi.release_capture(rid)
            raise HelperError("failed", f"preparing Kismet failed: {exc}") from exc

        cmd = self._launch_cmd(kismet, run_user)
        try:
            proc = self._run(cmd, 30.0)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            self.wifi.release_capture(rid)
            raise HelperError("failed", f"could not launch Kismet: {exc}") from exc
        if proc.returncode != 0:
            self.wifi.release_capture(rid)
            raise HelperError(
                "failed",
                "could not start Kismet",
                {"output": (proc.stderr or proc.stdout).strip()},
            )

        # systemd-run returns as soon as the unit is launched, not when Kismet
        # is up. Settle, and if it exited straight away surface its log rather
        # than reporting a success that shows nothing in the dashboard.
        ready = self._await_ready()
        if ready == "died":
            self.wifi.release_capture(rid)
            raise HelperError(
                "failed",
                "Kismet started but exited right away. Its log:",
                {"output": self._journal() or "(no log captured)"},
            )
        self._write_claim(
            {
                "radio": rid,
                "interface": iface,
                "phy": claimed["phy"],
                "mode": mode,
                "band": request.get("band"),
                "channel": request.get("channel"),
                "started": _now(),
            }
        )
        log.info("Kismet started on %s (radio %s, %s)", iface, rid, mode)
        result = self.status()
        if ready == "slow":
            result["notes"] = [
                "Kismet is running but its web server has not answered yet; "
                "give it a moment and reload"
            ]
        return result

    def _await_ready(self, tries: int = 10, delay: float = 0.8) -> str:
        """After launch, has Kismet stayed up and opened its web port?

        Returns 'ready' (web port answered), 'died' (the unit is gone) or
        'slow' (still up but the port has not answered within the budget)."""
        host, _, port = self.cfg.bind.rpartition(":")
        try:
            portnum = int(port)
        except ValueError:
            portnum = 2501
        for _ in range(max(1, tries)):
            if not self._active(UNIT):
                return "died"
            if self._probe(host, portnum):
                return "ready"
            self._sleep(delay)
        return "slow"

    def _run_user(self) -> str | None:
        """The Unix user to run Kismet as, or None to run as root.

        The Kismet package creates a `kismet` *group*, not a user, so the old
        default of running as user `kismet` failed with 'no such user'. If a
        user is named in helper.yaml it must exist; with none set, run as root
        (reliable on a dedicated Pi — the suid capture helpers are not needed)."""
        if not self.cfg.user:
            return None
        try:
            pwd.getpwnam(self.cfg.user)
        except KeyError as exc:
            raise HelperError(
                "failed",
                f"the Kismet user '{self.cfg.user}' does not exist on this node; "
                "create it, or set kismet.user: null in helper.yaml to run as root",
            ) from exc
        return self.cfg.user

    def _launch_cmd(self, kismet: str, run_user: str | None) -> list[str]:
        """A transient systemd unit that runs Kismet until it is stopped.

        Kismet reads its base config and everything it `include=`s from the
        packaged config dir (/etc/kismet), and auto-loads kismet_site.conf
        there last — that is the file pimon writes the source and httpd
        settings into. We deliberately do NOT pass --confdir: since Kismet
        2026-10-R1 that moves the whole config dir, so the shipped kismet.conf's
        hard include of kismet_httpd.conf would resolve into pimon's state dir
        (where it does not exist) and Kismet would exit. --homedir is enough:
        it relocates ${HOME}, so the web login Kismet writes on first run lands
        in <state_dir>/.kismet/ and survives restarts, not in root's home."""
        unit = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            "--description=pimon Kismet capture",
            "--property=Restart=no",
            # Capture needs these when Kismet is dropped to a non-root user.
            "--property=AmbientCapabilities=CAP_NET_ADMIN CAP_NET_RAW",
        ]
        if run_user:
            unit.append(f"--property=User={run_user}")
        return [
            *unit,
            "--",
            kismet,
            "--no-ncurses",
            "--homedir",
            str(self.cfg.state_dir),
        ]

    def stop(self) -> dict[str, Any]:
        if not self._active(UNIT):
            # Already stopped: still release the radio if a claim lingers.
            rid = self._read_claim().get("radio")
            notes = self.wifi.release_capture(rid) if self.wifi and rid else []
            self._write_claim(None)
            return {"stopped": True, "notes": notes}
        proc = self._run(["systemctl", "stop", UNIT], 60.0)
        if proc.returncode != 0:
            raise HelperError(
                "failed", "could not stop Kismet", {"output": proc.stderr.strip()}
            )
        rid = self._read_claim().get("radio")
        notes = self.wifi.release_capture(rid) if self.wifi and rid else []
        self._write_claim(None)
        log.info("Kismet stopped; radio %s released", rid)
        return {"stopped": True, "notes": notes}

    def _write_config(self, source: str) -> None:
        self.cfg.config_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cfg.config_file.with_suffix(".pimon-tmp")
        tmp.write_text(self.render_config(source))
        tmp.replace(self.cfg.config_file)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pimon.helper.kismet")
    parser.add_argument("command", choices=["status", "install-job"])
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
    ctl = KismetController(cfg.kismet, run_command, config_path=args.config)
    if args.command == "install-job":
        return ctl.run_install_job()
    json.dump(ctl.status(), sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
