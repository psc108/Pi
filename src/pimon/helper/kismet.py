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
import re
import shutil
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
_RADIO_RE = re.compile(r"^[0-9a-f]{12}$")
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_MAX_LOG = 8000
_ENV = {"PATH": _PATH, "LANG": "C.UTF-8"}


def _now() -> float:
    return time.time()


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
        }
        if not running and self._last_failed():
            out["error"] = self._journal()
        return out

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
        rid = request.get("radio")
        if not isinstance(rid, str) or not _RADIO_RE.match(rid):
            raise HelperError("invalid", "radio must be its 12-hex-digit MAC address")
        mode = request.get("mode", "hop")
        if mode not in ("hop", "band", "lock"):
            raise HelperError("invalid", "mode must be hop, band or lock")

        claimed = self.wifi.claim_for_capture(rid)
        iface = claimed["interface"]
        source = self._source_line(iface, request)
        try:
            self._write_config(source)
            self.cfg.log_dir.mkdir(parents=True, exist_ok=True)
            if self.cfg.user:
                shutil.chown(self.cfg.log_dir, user=self.cfg.user)
        except (OSError, LookupError) as exc:
            self.wifi.release_capture(rid)
            raise HelperError("failed", f"preparing Kismet failed: {exc}") from exc

        cmd = self._launch_cmd(kismet)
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
        return self.status()

    def _launch_cmd(self, kismet: str) -> list[str]:
        """A transient systemd unit that runs Kismet until it is stopped.

        Kismet reads /etc/kismet/kismet_site.conf (its default site override),
        where pimon has written the source and httpd settings; --confdir points
        its per-user files (the web login it sets on first run) at pimon's
        state dir so they survive and are not in root's home."""
        unit = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            "--description=pimon Kismet capture",
            "--property=Restart=no",
            # Capture needs these even when Kismet drops to the kismet user.
            "--property=AmbientCapabilities=CAP_NET_ADMIN CAP_NET_RAW",
        ]
        if self.cfg.user:
            unit.append(f"--property=User={self.cfg.user}")
        return [
            *unit,
            "--",
            kismet,
            "--no-ncurses",
            "--homedir",
            str(self.cfg.state_dir),
            "--confdir",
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
    parser.add_argument("command", choices=["status"])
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
    json.dump(ctl.status(), sys.stdout, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
