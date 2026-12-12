"""Passive packet capture (tcpdump / tshark) to a pcap, from the dashboard.

Layer 2 of the wireless toolset. It borrows the same adapter-claim model as
Kismet: a capture takes a radio for itself (NetworkManager off it, its pimon
roles paused), puts the interface into monitor mode on a chosen channel, and
runs tcpdump or tshark as a transient unit (`pimon-capture.service`) writing a
.pcap. Only one of Kismet or a capture can own monitor mode at a time; the
Wi-Fi card leaves a claimed radio alone.

Captures run until stopped (with a safety time cap). The resulting files sit in
`out_dir`, world-readable so the agent can stream them to the browser, and are
listed on the card. hcx*/aircrack analysis of them is layered on next.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pimon.helper.config import DEFAULT_CONFIG_PATH, CaptureConfig
from pimon.helper.protocol import HelperError

if TYPE_CHECKING:
    from pimon.helper.wifi import Wifi

log = logging.getLogger("pimon.helper.capture")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
UNIT = "pimon-capture.service"
# A sibling transient unit that hops the monitor interface across channels
# while the capture records, so a sweep catches activity on any channel.
HOP_UNIT = "pimon-caphop.service"
_HOP_BANDS = ("all", "2.4", "5")
_HOP_DWELL_MS = (100, 2000, 250)  # min, max, default
TOOLS = ("tcpdump", "tshark")
_RADIO_RE = re.compile(r"^[0-9a-f]{12}$")
# Files the card lists, downloads and deletes: raw captures and the
# hashcat-ready hashes derived from them.
_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng|hc22000)$")
# Only raw captures can be analysed for handshakes.
_CAPTURE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng)$")
_EXTS = ("pcap", "pcapng", "hc22000")
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# A tshark display filter the inspector will accept: printable, one line,
# bounded. It is passed as an argv element (no shell), so this only keeps
# input sane and lets tshark reject anything it cannot parse.
_FILTER_RE = re.compile(r"^[-0-9A-Za-z_.:/ ()\"'!=<>&|~^+*\[\]]{1,200}$")
# tshark's own summary columns, so the list reads like its default output and
# works for any link type (802.11 monitor frames, Ethernet, …).
_INSPECT_FIELDS = (
    "frame.number",
    "frame.time_relative",
    "_ws.col.Source",
    "_ws.col.Destination",
    "_ws.col.Protocol",
    "frame.len",
    "_ws.col.Info",
)
# Cap how many summary rows we read from one file, to bound memory/time on a
# long capture; the inspector pages within this and says when it is hit.
_INSPECT_MAX = 50000

# Fields for the relationship map: enough 802.11 addressing to see who talks to
# (or probes for) whom, plus SSID and signal for labels and a proximity cue.
_GRAPH_FIELDS = (
    "wlan.fc.type_subtype",
    "wlan.sa",
    "wlan.da",
    "wlan.bssid",
    "wlan.ssid",
    "wlan_radio.signal_dbm",
)
# Fields for device identity. Management frames (names, WPS, capabilities,
# security) read even on encrypted networks; DHCP/NetBIOS only on open ones.
_DEVICE_FIELDS = (
    "wlan.fc.type_subtype",
    "wlan.sa",
    "wlan.sa_resolved",
    "wlan.bssid",
    "wlan.ssid",
    "wps.device_name",
    "wps.manufacturer",
    "wps.model_name",
    "wps.model_number",
    "wps.serial_number",
    "wlan.tag.number",
    "wlan.ext_tag.number",
    "wlan.rsn.akms.type",
    "wlan.rsn.version",
    "dhcp.option.hostname",
    "dhcp.option.vendor_class_id",
    "nbns.name",
    "dns.resp.name",
    "dns.ptr.domain_name",
    "dns.srv.target",
    "http.user_agent",
    "http.server",
)
# Fields for the auth/handshake hunter: the join sequence (auth, association,
# reassociation, deauth/disassoc) and the EAPOL 4-way handshake, with the
# channel so you can see *where* (which channel/AP) a device authenticates.
_AUTH_FIELDS = (
    "frame.number",
    "frame.time_relative",
    "wlan.fc.type_subtype",
    "wlan.sa",
    "wlan.da",
    "wlan.bssid",
    "wlan.ssid",
    "wlan_radio.channel",
    "_ws.col.Info",
)
# Management subtype → human label. EAPOL is handled separately.
_AUTH_SUBTYPES = {
    0x00: "Assoc request",
    0x01: "Assoc response",
    0x02: "Reassoc request",
    0x03: "Reassoc response",
    0x0A: "Disassoc",
    0x0B: "Authentication",
    0x0C: "Deauth",
}
# tshark display filter: the management join frames plus EAPOL key frames.
_AUTH_FILTER = (
    "wlan.fc.type_subtype==0x00 || wlan.fc.type_subtype==0x01 || "
    "wlan.fc.type_subtype==0x02 || wlan.fc.type_subtype==0x03 || "
    "wlan.fc.type_subtype==0x0a || wlan.fc.type_subtype==0x0b || "
    "wlan.fc.type_subtype==0x0c || eapol"
)
_AUTH_MAX = 5000
_GRAPH_MAX_NODES = 400
_GRAPH_MAX_EDGES = 800
# Addresses that are not a real peer to draw an edge to.
_SKIP_DST = frozenset({"", "ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00"})


def _now() -> float:
    return time.time()


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_random(mac: str) -> bool:
    # Locally-administered bit (0x02) in the first octet marks a randomised MAC.
    try:
        return bool(int(mac.split(":", 1)[0], 16) & 0x02)
    except ValueError:
        return False


def _security(akms: str, rsnver: str) -> str:
    # RSN AKM suite types: 8 = SAE (WPA3), 2/6 = PSK (WPA2-Personal),
    # 1/5 = 802.1X (WPA2-Enterprise). No RSN element → open/WEP.
    types = {t.strip() for t in akms.split(",") if t.strip()}
    if "8" in types:
        return "WPA3"
    if types & {"1", "5"}:
        return "WPA2-Enterprise"
    if types & {"2", "6"} or rsnver:
        return "WPA2"
    return "open"


def _wifi_gen(d: dict[str, Any]) -> str:
    if d.get("eht"):
        return "Wi-Fi 7"
    if d.get("he"):
        return "Wi-Fi 6"
    if d.get("vht"):
        return "Wi-Fi 5"
    if d.get("ht"):
        return "Wi-Fi 4"
    return "legacy"


def _decode_ssid(raw: str) -> str:
    """tshark emits wlan.ssid as a hex byte string in -T fields output. Decode
    it to text when it is printable (e.g. '52696e67...' → 'Ring Setup fc'),
    otherwise keep what we got (a genuinely non-printable or already-text SSID)."""
    s = raw.strip()
    if not s or len(s) % 2 or not re.fullmatch(r"[0-9a-fA-F]+", s):
        return s
    try:
        text = bytes.fromhex(s).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return s
    # Accept only if it is real text (printable, no control bytes); a hex-looking
    # but binary SSID decodes to control characters and we keep the original.
    if (
        text
        and all(ch == "\t" or 0x20 <= ord(ch) <= 0x10FFFF for ch in text)
        and not any(ord(ch) < 0x20 and ch != "\t" for ch in text)
    ):
        return text
    return s


# Keyword → what the device most likely is and does. Matched against the
# decoded SSIDs, mDNS service names, WPS make/model and DHCP vendor class —
# the signals that actually name a product, unlike the chipset OUI.
_DEVICE_KINDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("ring",), "Ring smart doorbell / security camera"),
    (("wyze",), "Wyze security camera"),
    (("arlo",), "Arlo security camera"),
    (("blink",), "Blink security camera"),
    (("eufy", "anker"), "Eufy / Anker camera or doorbell"),
    (("nest",), "Google Nest device (camera / thermostat / speaker)"),
    (("tapo", "kasa", "tp-link", "tplink"), "TP-Link smart-home device"),
    (("shelly",), "Shelly smart relay / sensor"),
    (("sonos",), "Sonos speaker"),
    (
        ("_googlecast", "googlecast", "chromecast", "google-home", "nest-mini"),
        "Google Cast / smart speaker",
    ),
    (
        ("_airplay", "_raop", "appletv", "apple-tv", "apple tv", "homepod"),
        "Apple AirPlay device (TV / speaker)",
    ),
    (("roku",), "Roku media player"),
    (("firetv", "fire-tv", "amazon", "alexa", "echo"), "Amazon Fire TV / Echo device"),
    (("_hue", "hue-", "lifx", "wiz", "nanoleaf", "govee"), "Smart lighting"),
    (("ecobee", "thermostat", "honeywell", "tado"), "Smart thermostat"),
    (
        (
            "_ipp",
            "_pdl-datastream",
            "_printer",
            "hp-",
            "brother",
            "epson",
            "canon",
            "lexmark",
        ),
        "Network printer",
    ),
    (("tesla",), "Tesla vehicle / charger"),
    (
        ("esp_", "esp-", "espressif", "tasmota", "sonoff", "tuya", "smartlife"),
        "ESP/Tuya DIY IoT module",
    ),
    (("direct-",), "Wi-Fi Direct peer (often a printer, TV or Cast target)"),
)


def _classify(d: dict[str, Any]) -> str:
    """A best-effort 'what is this and what is it for' from the identity signals
    we can see passively. Empty when nothing matches."""
    wps = d.get("wps") or {}
    text = " ".join(
        [
            *d.get("advertised", ()),
            *d.get("probed", ()),
            *d.get("mdns", ()),
            d.get("vendor_class") or "",
            d.get("hostname") or "",
            str(wps.get("manufacturer") or ""),
            str(wps.get("model_name") or ""),
        ]
    ).lower()
    kind = ""
    for keys, label in _DEVICE_KINDS:
        if any(k in text for k in keys):
            kind = label
            break
    # A device broadcasting its own "... Setup" / "... Config" SSID is in
    # onboarding mode — it is waiting to be added to a network.
    setup = d.get("role") == "ap" and any(
        re.search(r"\b(setup|config|_config|-setup)\b", s.lower())
        for s in d.get("advertised", ())
    )
    if setup:
        kind = (
            f"{kind} — in setup / onboarding mode"
            if kind
            else "A device in setup / onboarding mode (broadcasting its own Wi-Fi)"
        )
    return kind


def _eapol_msg(info: str) -> str:
    """Which WPA 4-way handshake message an EAPOL-Key frame is, read from
    tshark's own Info column (e.g. 'Key (Message 2 of 4)'). Robust across
    Wireshark versions, unlike the raw key-info field, which moved namespaces."""
    m = re.search(r"[Mm]essage (\d) of 4", info or "")
    if m:
        return f"EAPOL M{m.group(1)}"
    low = (info or "").lower()
    if "group" in low:
        return "EAPOL (group key)"
    return "EAPOL key"


def _as_rssi(value: str) -> int | None:
    # signal_dbm may be comma-separated per antenna; take the strongest.
    best: int | None = None
    for part in value.split(","):
        try:
            dbm = int(part)
        except ValueError:
            continue
        if best is None or dbm > best:
            best = dbm
    return best


class CaptureController:
    def __init__(
        self,
        cfg: CaptureConfig,
        runner: Runner,
        config_path: Path = DEFAULT_CONFIG_PATH,
        wifi: Wifi | None = None,
        which: Callable[[str], str | None] | None = None,
        kismet_busy: Callable[[], str | None] = lambda: None,
    ) -> None:
        self.cfg = cfg
        self._run = runner
        self.config_path = config_path
        self.wifi = wifi
        self._which = which or (lambda name: shutil.which(name, path=_PATH))
        # The radio Kismet has claimed, so a capture never fights it for the
        # adapter (set by the helper; see ops.py).
        self._kismet_busy = kismet_busy
        self.claim_file = cfg.state_dir / "claim.json"
        self._sleep: Callable[[float], None] = time.sleep

    # ------------------------------------------------------------ claim

    def _read_claim(self) -> dict[str, Any]:
        try:
            data = json.loads(self.claim_file.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def claimed_radio(self) -> str | None:
        """The radio this capture holds. Tied to the claim file, not the unit:
        the radio stays reserved after the capture ends until it is stopped, so
        the Wi-Fi card does not grab a half-released adapter."""
        rid = self._read_claim().get("radio")
        return rid if isinstance(rid, str) else None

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
                ["journalctl", "-u", UNIT, "-n", "40", "--no-pager", "-o", "cat"], 15.0
            )
        except (FileNotFoundError, subprocess.SubprocessError):
            return ""
        return (proc.stdout or proc.stderr or "").strip()[-8000:]

    # ------------------------------------------------------------ status

    def _files(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        with contextlib.suppress(OSError):
            paths = [p for ext in _EXTS for p in self.cfg.out_dir.glob(f"*.{ext}")]
            for p in sorted(paths, key=lambda q: q.stat().st_mtime, reverse=True):
                st = p.stat()
                out.append(
                    {
                        "name": p.name,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                        "kind": "hashes" if p.suffix == ".hc22000" else "capture",
                    }
                )
        return out

    def status(self) -> dict[str, Any]:
        running = self._active(UNIT)
        claim = self._read_claim()
        tools = {t: bool(self._which(t)) for t in TOOLS}
        return {
            "configured": True,
            "can_capture": any(tools.values()),
            "can_analyze": bool(self._which("hcxpcapngtool")),
            "can_inspect": bool(self._which("tshark")),
            "can_map": bool(self._which("tshark")),
            "tools": tools,
            "running": running,
            "capture": (claim or None) if claim else None,
            "process_ended": bool(claim) and not running,
            "out_dir": str(self.cfg.out_dir),
            "files": self._files(),
        }

    # ------------------------------------------------------------ start/stop

    def start(self, request: dict[str, Any]) -> dict[str, Any]:
        if not self.cfg.enabled:
            raise HelperError("forbidden", "packet capture is disabled in helper.yaml")
        if self.wifi is None:
            raise HelperError("forbidden", "Wi-Fi management is off; capture needs it")
        tool = request.get("tool", "tcpdump")
        if tool not in TOOLS:
            raise HelperError("invalid", "tool must be tcpdump or tshark")
        binary = self._which(tool)
        if not binary:
            raise HelperError(
                "failed",
                f"{tool} is not installed; add it from the Wireless tools card first",
            )
        rid = request.get("radio")
        if not isinstance(rid, str) or not _RADIO_RE.match(rid):
            raise HelperError("invalid", "radio must be its 12-hex-digit MAC address")

        if self._kismet_busy():
            raise HelperError(
                "conflict", "Kismet is capturing on the adapter; stop it first"
            )
        if self._active(UNIT) or self.claimed_radio():
            raise HelperError("conflict", "a capture is already running; stop it first")
        self._radio_can_monitor(rid)

        hop = bool(request.get("hop"))
        band = request.get("band", "all")
        hop_channels: list[int] = []
        dwell_ms = _HOP_DWELL_MS[2]
        if hop:
            if band not in _HOP_BANDS:
                raise HelperError("invalid", "band must be all, 2.4 or 5")
            hop_channels = self._hop_channels(rid, band)
            if not hop_channels:
                raise HelperError(
                    "invalid", f"this radio has no usable channels in {band} GHz"
                )
            raw = request.get("dwell_ms", _HOP_DWELL_MS[2])
            if isinstance(raw, int) and not isinstance(raw, bool):
                dwell_ms = max(_HOP_DWELL_MS[0], min(_HOP_DWELL_MS[1], raw))

        channel = request.get("channel")
        valid_ch = (
            isinstance(channel, int) and not isinstance(channel, bool) and channel >= 1
        )
        if not valid_ch:
            if hop:
                channel = hop_channels[0]  # a starting channel; the hopper takes over
            else:
                raise HelperError("invalid", "a channel is needed to capture")

        claimed = self.wifi.claim_for_capture(rid)
        iface = claimed["interface"]
        try:
            self._to_monitor(iface, channel)
            self.cfg.out_dir.mkdir(parents=True, exist_ok=True)
            # Force 0755 regardless of the helper's umask: the agent (user
            # pimon) must traverse here to stream pcaps for download.
            self.cfg.out_dir.chmod(0o755)
            # tshark/dumpcap write the richer pcapng format natively; tcpdump
            # (libpcap) can only write the older, limited pcap. Name the file
            # for what it actually is, so analysis tools see pcapng.
            ext = "pcapng" if tool == "tshark" else "pcap"
            stamp = time.strftime("%Y%m%d-%H%M%S")
            where = "hop" if hop else f"ch{channel}"
            fname = f"cap-{iface}-{where}-{stamp}.{ext}"
            cmd = self._launch_cmd(binary, tool, iface, fname)
            proc = self._run(cmd, 30.0)
            if proc.returncode != 0:
                raise HelperError(
                    "failed", "could not start the capture",
                    {"output": (proc.stderr or proc.stdout).strip()},
                )  # fmt: skip
        except HelperError:
            self.wifi.release_capture(rid)
            raise
        except (OSError, subprocess.SubprocessError) as exc:
            self.wifi.release_capture(rid)
            raise HelperError("failed", f"preparing the capture failed: {exc}") from exc

        if not self._await_up():
            self.wifi.release_capture(rid)
            raise HelperError(
                "failed",
                f"{tool} started but exited right away. Its log:",
                {"output": self._journal() or "(no log captured)"},
            )
        if hop:
            hp = self._run(self._hop_cmd(iface, hop_channels, dwell_ms), 30.0)
            if hp.returncode != 0:
                self._run(["systemctl", "stop", UNIT], 60.0)
                self.wifi.release_capture(rid)
                raise HelperError(
                    "failed", "could not start channel hopping",
                    {"output": (hp.stderr or hp.stdout).strip()},
                )  # fmt: skip
        self._write_claim(
            {
                "radio": rid,
                "interface": iface,
                "tool": tool,
                "channel": channel,
                "hop": hop,
                "band": band if hop else None,
                "hop_channels": hop_channels if hop else None,
                "dwell_ms": dwell_ms if hop else None,
                "file": fname,
                "started": _now(),
            }
        )
        log.info("capture started: %s on %s %s -> %s", tool, iface,
                 f"hop {band}" if hop else f"ch {channel}", fname)  # fmt: skip
        return self.status()

    def _hop_channels(self, rid: str, band: str) -> list[int]:
        radio = next((r for r in self.wifi.inventory() if r["id"] == rid), None)
        out: list[int] = []
        for c in (radio or {}).get("channels", []):
            ch = c.get("channel")
            if c.get("disabled") or not isinstance(ch, int):
                continue
            if band != "all" and str(c.get("band")) != band:
                continue
            if ch not in out:
                out.append(ch)
        return out

    def _hop_cmd(self, iface: str, channels: list[int], dwell_ms: int) -> list[str]:
        # A tiny shell loop that walks the channel list forever; systemd stops
        # it on capture stop (and RuntimeMaxSec caps a forgotten one). iface is
        # system-controlled and channels are ints, so the string is safe.
        chlist = " ".join(str(c) for c in channels)
        dwell = f"{dwell_ms / 1000:.3f}"
        loop = (
            f"while true; do for ch in {chlist}; do "
            f'iw dev {iface} set channel "$ch" 2>/dev/null; sleep {dwell}; '
            f"done; done"
        )
        return [
            "systemd-run",
            f"--unit={HOP_UNIT}",
            "--collect",
            "--quiet",
            "--description=pimon capture channel hopper",
            "--property=Restart=no",
            f"--property=RuntimeMaxSec={self.cfg.max_seconds}",
            "--property=AmbientCapabilities=CAP_NET_ADMIN",
            "--",
            "/bin/sh",
            "-c",
            loop,
        ]

    def _radio_can_monitor(self, rid: str) -> None:
        radio = next((r for r in self.wifi.inventory() if r["id"] == rid), None)
        if radio is None:
            raise HelperError("not_found", "no radio with that address")
        if not any("monitor" in s for s in radio.get("allowed", [])):
            raise HelperError(
                "invalid", "this radio cannot do monitor mode, so it cannot capture"
            )

    def _to_monitor(self, iface: str, channel: int) -> None:
        """Put the claimed interface into monitor mode on one channel."""

        def must(cmd: list[str]) -> None:
            proc = self._run(cmd, 20.0)
            if proc.returncode != 0:
                raise HelperError(
                    "failed", f"{' '.join(cmd)} failed",
                    {"output": (proc.stderr or proc.stdout).strip()},
                )  # fmt: skip

        self._run(["ip", "link", "set", iface, "down"], 20.0)
        must(["iw", "dev", iface, "set", "type", "monitor"])
        self._run(["ip", "link", "set", iface, "up"], 20.0)
        must(["iw", "dev", iface, "set", "channel", str(channel)])

    def _launch_cmd(self, binary: str, tool: str, iface: str, fname: str) -> list[str]:
        unit = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            "--description=pimon packet capture",
            "--property=Restart=no",
            f"--property=RuntimeMaxSec={self.cfg.max_seconds}",
            # Write inside out_dir with a bare name so tcpdump's apparmor
            # profile (cwd-relative) is satisfied.
            f"--working-directory={self.cfg.out_dir}",
            "--property=AmbientCapabilities=CAP_NET_ADMIN CAP_NET_RAW",
        ]
        if tool == "tcpdump":
            # -U: write each packet out, so a running file is non-empty; -s 0:
            # full frames. No -Z: stay root, keep the file root-owned then
            # world-readable (the dir is 0755) for the agent to stream.
            prog = [binary, "-i", iface, "-s", "0", "-U", "-w", fname]
        else:  # tshark
            prog = [binary, "-i", iface, "-w", fname]
        return [*unit, "--", *prog]

    def _await_up(self, tries: int = 8, delay: float = 0.6) -> bool:
        for _ in range(max(1, tries)):
            if self._active(UNIT):
                return True
            self._sleep(delay)
        return self._active(UNIT)

    def stop(self) -> dict[str, Any]:
        rid = self._read_claim().get("radio")
        fname = self._read_claim().get("file")
        # Stop the channel hopper first (best effort), then the capture.
        if self._active(HOP_UNIT):
            self._run(["systemctl", "stop", HOP_UNIT], 30.0)
        if self._active(UNIT):
            proc = self._run(["systemctl", "stop", UNIT], 60.0)
            if proc.returncode != 0:
                raise HelperError(
                    "failed", "could not stop the capture",
                    {"output": proc.stderr.strip()},
                )  # fmt: skip
        # Make the finished file readable to the agent for download.
        if isinstance(fname, str) and _FILE_RE.match(fname):
            with contextlib.suppress(OSError):
                (self.cfg.out_dir / fname).chmod(0o644)
        notes = self.wifi.release_capture(rid) if self.wifi and rid else []
        self._write_claim(None)
        self._prune()
        log.info("capture stopped (radio %s)", rid)
        return {"stopped": True, "file": fname, "notes": notes}

    def _prune(self) -> None:
        files = self._files()
        for f in files[self.cfg.keep :]:
            with contextlib.suppress(OSError):
                (self.cfg.out_dir / f["name"]).unlink()

    def delete(self, name: Any) -> dict[str, Any]:
        if not isinstance(name, str) or not _FILE_RE.match(name):
            raise HelperError("invalid", "not a capture file name")
        if self._read_claim().get("file") == name and self._active(UNIT):
            raise HelperError(
                "conflict", "that capture is still running; stop it first"
            )
        path = self.cfg.out_dir / name
        if not path.exists():
            raise HelperError("not_found", "no such capture file")
        path.unlink()
        return {"deleted": name}

    def analyze(self, name: Any) -> dict[str, Any]:
        """Extract WPA PMKIDs/handshakes from a saved capture into a
        hashcat-ready .hc22000 with hcxpcapngtool. Read-only on the capture;
        passive — no transmit. Leaves room for a live hcxdumptool source later:
        it would just drop a .pcapng here for the same path to convert."""
        if not isinstance(name, str) or not _CAPTURE_RE.match(name):
            raise HelperError("invalid", "analysis needs a .pcap or .pcapng capture")
        tool = self._which("hcxpcapngtool")
        if not tool:
            raise HelperError(
                "failed",
                "hcxtools is not installed; add it from the Wireless tools card first",
            )
        src = self.cfg.out_dir / name
        if not src.is_file():
            raise HelperError("not_found", "no such capture file")
        stem = name.rsplit(".", 1)[0]
        out = self.cfg.out_dir / f"{stem}.hc22000"
        proc = self._run([tool, "-o", str(out), str(src)], 300.0)
        summary = (proc.stdout or "") + (proc.stderr or "")
        found = out.is_file() and out.stat().st_size > 0
        if found:
            with contextlib.suppress(OSError):
                out.chmod(0o644)
        else:
            # hcxpcapngtool writes an empty file when there's nothing; drop it.
            with contextlib.suppress(OSError):
                out.unlink()
        if proc.returncode != 0 and not found:
            raise HelperError(
                "failed", "hcxpcapngtool could not read that capture",
                {"output": summary.strip()[-8000:] or "(no output)"},
            )  # fmt: skip
        log.info("analysed %s: hashes=%s", name, found)
        return {
            "analyzed": name,
            "produced": out.name if found else None,
            "found": found,
            "summary": summary.strip()[-8000:],
        }

    def inspect(self, request: dict[str, Any]) -> dict[str, Any]:
        """Read a saved capture with tshark: a paged packet list (who talks to
        whom, timing — propagation), or one packet's full dissection and hex
        (content). Read-only on the file; tshark transmits nothing."""
        name = request.get("name")
        if not isinstance(name, str) or not _CAPTURE_RE.match(name):
            raise HelperError("invalid", "inspection needs a .pcap or .pcapng capture")
        tool = self._which("tshark")
        if not tool:
            raise HelperError(
                "failed",
                "tshark is not installed; add it from the Wireless tools card first",
            )
        src = self.cfg.out_dir / name
        if not src.is_file():
            raise HelperError("not_found", "no such capture file")
        dfilter = request.get("filter")
        if dfilter is not None and (
            not isinstance(dfilter, str) or not _FILTER_RE.match(dfilter)
        ):
            raise HelperError("invalid", "that display filter is not allowed")

        packet = request.get("packet")
        if packet is not None:
            return self._inspect_one(tool, src, name, packet)
        return self._inspect_list(tool, src, name, dfilter, request)

    def auth(self, name: Any) -> dict[str, Any]:
        """Pull the join sequence out of a capture: authentication,
        (re)association, deauth/disassoc and the EAPOL 4-way handshake — who,
        which AP, which SSID and which channel. Read-only; transmits nothing.

        Only frames on the capture's channel are here: a device's join appears
        only if we were listening on its AP's channel when it happened."""
        if not isinstance(name, str) or not _CAPTURE_RE.match(name):
            raise HelperError("invalid", "auth view needs a .pcap or .pcapng capture")
        tool = self._which("tshark")
        if not tool:
            raise HelperError(
                "failed",
                "tshark is not installed; add it from the Wireless tools card first",
            )
        src = self.cfg.out_dir / name
        if not src.is_file():
            raise HelperError("not_found", "no such capture file")
        cmd = [tool, "-r", str(src), "-n", *self._decrypt_opts(),
               "-Y", _AUTH_FILTER, "-T", "fields", "-E", "separator=\t",
               "-E", "occurrence=f"]  # fmt: skip
        for field in _AUTH_FIELDS:
            cmd += ["-e", field]
        proc = self._run(cmd, 120.0)
        if proc.returncode != 0 and not proc.stdout:
            raise HelperError(
                "failed", "tshark could not read that capture",
                {"output": (proc.stderr or "").strip()[-4000:] or "(no output)"},
            )  # fmt: skip
        return self._build_auth(name, proc.stdout or "")

    def _build_auth(self, name: str, out: str) -> dict[str, Any]:
        rows = [ln for ln in out.splitlines() if ln]
        truncated = len(rows) > _AUTH_MAX
        events = []
        for line in rows[:_AUTH_MAX]:
            f = line.split("\t")
            f += [""] * (len(_AUTH_FIELDS) - len(f))
            no, trel, sub, sa, da, bssid, ssid, chan, info = f[: len(_AUTH_FIELDS)]
            try:
                code = int(sub, 0) if sub else -1
            except ValueError:
                code = -1
            # Management join frames are keyed by subtype; anything else matched
            # the filter because it is EAPOL — label it from the Info column.
            kind = _AUTH_SUBTYPES[code] if code in _AUTH_SUBTYPES else _eapol_msg(info)
            sa, da, bssid = (
                sa.strip().lower(),
                da.strip().lower(),
                bssid.strip().lower(),
            )
            # AP is the BSSID; the station is the other address in the exchange.
            ap = bssid
            sta = sa if sa and sa != bssid else da
            events.append(
                {
                    "no": _as_int(no, 0),
                    "time": trel.strip(),
                    "kind": kind,
                    "sta": sta,
                    "ap": ap,
                    "ssid": _decode_ssid(ssid),
                    "channel": _as_int(chan, 0) or None,
                }
            )
        return {
            "name": name,
            "count": len(events),
            "truncated": truncated,
            "events": events,
        }

    def _inspect_one(
        self, tool: str, src: Path, name: str, packet: Any
    ) -> dict[str, Any]:
        if not isinstance(packet, int) or not 1 <= packet <= 10_000_000:
            raise HelperError("invalid", "packet must be a frame number")
        cmd = [
            tool, "-r", str(src), "-n", "-o", "nameres.mac_name:false",
            *self._decrypt_opts(),
            "-Y", f"frame.number=={packet}", "-V", "-x",
        ]  # fmt: skip
        proc = self._run(cmd, 60.0)
        text = (proc.stdout or "").strip()
        if proc.returncode != 0 and not text:
            raise HelperError(
                "failed", "tshark could not read that packet",
                {"output": (proc.stderr or "").strip()[-4000:] or "(no output)"},
            )  # fmt: skip
        if not text:
            raise HelperError("not_found", "no such packet in this capture")
        return {"mode": "detail", "name": name, "packet": packet, "text": text[:200000]}

    def _inspect_list(
        self, tool: str, src: Path, name: str, dfilter: str | None, req: dict[str, Any]
    ) -> dict[str, Any]:
        offset = max(1, _as_int(req.get("offset"), 1))
        limit = min(1000, max(1, _as_int(req.get("limit"), 200)))
        cmd = [tool, "-r", str(src), "-n", "-o", "nameres.mac_name:false",
               *self._decrypt_opts()]  # fmt: skip
        if dfilter:
            cmd += ["-Y", dfilter]
        cmd += ["-T", "fields", "-E", "separator=\t"]
        for field in _INSPECT_FIELDS:
            cmd += ["-e", field]
        proc = self._run(cmd, 120.0)
        if proc.returncode != 0 and not proc.stdout:
            raise HelperError(
                "failed", "tshark could not read that capture",
                {"output": (proc.stderr or "").strip()[-4000:] or "(no output)"},
            )  # fmt: skip
        rows = [ln for ln in (proc.stdout or "").splitlines() if ln]
        truncated = len(rows) > _INSPECT_MAX
        rows = rows[:_INSPECT_MAX]
        total = len(rows)
        window = rows[offset - 1 : offset - 1 + limit]
        packets = [self._row(ln) for ln in window]
        return {
            "mode": "list",
            "name": name,
            "filter": dfilter,
            "offset": offset,
            "limit": limit,
            "total": total,
            "truncated": truncated,
            "packets": packets,
        }

    @staticmethod
    def _row(line: str) -> dict[str, Any]:
        # maxsplit keeps any stray tab inside the Info column intact.
        parts = line.split("\t", len(_INSPECT_FIELDS) - 1)
        parts += [""] * (len(_INSPECT_FIELDS) - len(parts))
        no, trel, src, dst, proto, length, info = parts
        return {
            "no": _as_int(no, 0),
            "time": trel,
            "src": src,
            "dst": dst,
            "proto": proto,
            "len": _as_int(length, 0),
            "info": info,
        }

    def graph(self, name: Any) -> dict[str, Any]:
        """A relationship map of a saved capture: APs, clients and probed-for
        SSIDs as nodes, with directed origination→destination edges (data =
        connected, assoc/auth = connect-attempt, probe req = probe, deauth).
        Signal (dBm) rides along as a proximity cue. Read-only; no transmit.

        The `gps` block is the seam for geolocation: it reports no fix today
        (a plain monitor capture carries none), and when a GPS source lands
        (gpsd / Kismet) node positions fill in and the UI switches to a map."""
        if not isinstance(name, str) or not _CAPTURE_RE.match(name):
            raise HelperError("invalid", "the map needs a .pcap or .pcapng capture")
        tool = self._which("tshark")
        if not tool:
            raise HelperError(
                "failed",
                "tshark is not installed; add it from the Wireless tools card first",
            )
        src = self.cfg.out_dir / name
        if not src.is_file():
            raise HelperError("not_found", "no such capture file")
        cmd = [tool, "-r", str(src), "-n", *self._decrypt_opts(),
               "-Y", "wlan", "-T", "fields",
               "-E", "separator=\t", "-E", "occurrence=f"]  # fmt: skip
        for field in _GRAPH_FIELDS:
            cmd += ["-e", field]
        proc = self._run(cmd, 120.0)
        if proc.returncode != 0 and not proc.stdout:
            raise HelperError(
                "failed", "tshark could not read that capture",
                {"output": (proc.stderr or "").strip()[-4000:] or "(no output)"},
            )  # fmt: skip
        selves, primary = self._self_identities()
        return self._build_graph(name, proc.stdout or "", selves, primary)

    def _self_identities(self) -> tuple[set[str], str | None]:
        """Our own radio MACs, so the map can mark where we are watching from.
        The capturing adapter is silent in monitor mode, so it rarely shows up
        as a device — we add an 'Us' marker for it regardless."""
        macs: set[str] = set()
        primary: str | None = None
        if self.wifi is None:
            return macs, primary
        try:
            inventory = self.wifi.inventory()
        except Exception:  # noqa: BLE001 - a map must not fail over inventory
            return macs, primary
        for radio in inventory:
            mac = str(radio.get("mac", "")).lower()
            if re.fullmatch(r"[0-9a-f:]{17}", mac):
                macs.add(mac)
                if primary is None:
                    primary = mac
        return macs, primary

    def _mark_self(
        self,
        nodes: dict[str, dict[str, Any]],
        selves: set[str],
        primary: str | None,
    ) -> list[str]:
        """Relabel our own radios as 'Us', or add a marker if none appeared.
        Returns the node ids to keep regardless of traffic."""
        present = [m for m in selves if m in nodes]
        for m in present:
            nodes[m]["type"] = "self"
            nodes[m]["label"] = "Us"
        if not present and primary:
            nodes[primary] = {"id": primary, "type": "self", "label": "Us",
                              "packets": 0, "rssi": None}  # fmt: skip
            present = [primary]
        return present

    def _build_graph(
        self,
        name: str,
        out: str,
        selves: set[str] | None = None,
        primary: str | None = None,
    ) -> dict[str, Any]:
        nodes: dict[str, dict[str, Any]] = {}
        edges: dict[tuple[str, str, str], dict[str, Any]] = {}
        ap_macs: set[str] = set()
        rows = out.splitlines()
        frames = min(len(rows), _INSPECT_MAX)

        def node(nid: str, ntype: str, label: str, rssi: int | None) -> None:
            n = nodes.get(nid)
            if n is None:
                n = {"id": nid, "type": ntype, "label": label, "packets": 0,
                     "rssi": None}  # fmt: skip
                nodes[nid] = n
            n["packets"] += 1
            if ntype == "ap":  # an AP label (SSID) wins over a bare MAC
                n["type"] = "ap"
                if label:
                    n["label"] = label
            if rssi is not None and (n["rssi"] is None or rssi > n["rssi"]):
                n["rssi"] = rssi

        def edge(s: str, d: str, kind: str, rssi: int | None) -> None:
            e = edges.get((s, d, kind))
            if e is None:
                e = {"src": s, "dst": d, "kind": kind, "packets": 0, "rssi": None}
                edges[(s, d, kind)] = e
            e["packets"] += 1
            if rssi is not None and (e["rssi"] is None or rssi > e["rssi"]):
                e["rssi"] = rssi

        for line in rows[:_INSPECT_MAX]:
            parts = line.split("\t")
            parts += [""] * (len(_GRAPH_FIELDS) - len(parts))
            ts, sa, da, bssid, ssid, sig = (p.strip() for p in parts[:6])
            ssid = _decode_ssid(ssid)
            rssi = _as_rssi(sig)
            try:
                code = int(ts, 0) if ts else -1
            except ValueError:
                code = -1
            typ, sub = code >> 4, code & 0xF
            if typ == 0 and sub in (8, 5):  # beacon / probe response
                ap = bssid or sa
                if ap:
                    ap_macs.add(ap)
                    node(ap, "ap", ssid, rssi)
            elif typ == 0 and sub == 4:  # probe request: client → SSID it wants
                if sa:
                    node(sa, "client", "", rssi)
                    sid = f"ssid:{ssid}" if ssid else "ssid:(wildcard)"
                    node(sid, "ssid", ssid or "(any)", None)
                    edge(sa, sid, "probe", rssi)
            elif typ == 0 and sub in (0, 2, 11):  # assoc/reassoc/auth request
                if sa and bssid:
                    ap_macs.add(bssid)
                    node(sa, "client", "", rssi)
                    node(bssid, "ap", "", rssi)
                    edge(sa, bssid, "attempt", rssi)
            elif typ == 0 and sub in (10, 12):  # disassoc / deauth
                if sa and da not in _SKIP_DST:
                    node(sa, "client", "", rssi)
                    node(da, "client", "", rssi)
                    edge(sa, da, "deauth", rssi)
            elif typ == 2 and sa and da not in _SKIP_DST:  # data: established
                node(sa, "client", "", rssi)
                node(da, "client", "", rssi)
                edge(sa, da, "connected", rssi)

        for mac in ap_macs:
            if mac in nodes:
                nodes[mac]["type"] = "ap"
        self_ids = self._mark_self(nodes, selves or set(), primary)
        node_list = sorted(nodes.values(), key=lambda n: n["packets"], reverse=True)
        edge_list = sorted(edges.values(), key=lambda e: e["packets"], reverse=True)
        kept = {n["id"] for n in node_list[:_GRAPH_MAX_NODES]} | set(self_ids)
        edge_list = [e for e in edge_list if e["src"] in kept and e["dst"] in kept]
        truncated = (
            len(node_list) > _GRAPH_MAX_NODES or len(edge_list) > _GRAPH_MAX_EDGES
        )
        node_list = [n for n in node_list if n["id"] in kept]
        edge_list = edge_list[:_GRAPH_MAX_EDGES]
        counts = {
            "ap": sum(n["type"] == "ap" for n in node_list),
            "client": sum(n["type"] == "client" for n in node_list),
            "ssid": sum(n["type"] == "ssid" for n in node_list),
        }
        return {
            "name": name,
            "frames": frames,
            "truncated": truncated,
            "nodes": node_list,
            "edges": edge_list,
            "counts": counts,
            # Geolocation seam: no position source yet. When gpsd / Kismet
            # supply fixes, set available=true and give nodes {lat, lon}.
            "gps": {"available": False, "source": None},
        }

    # ------------------------------------------------------- decryption keys

    @property
    def _keys_path(self) -> Path:
        return self.cfg.state_dir / "wpa_keys.json"

    def _read_keys(self) -> list[dict[str, str]]:
        try:
            data = json.loads(self._keys_path.read_text())
        except (OSError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        return [
            {"ssid": e["ssid"], "pmk": e["pmk"]}
            for e in data
            if isinstance(e, dict) and e.get("ssid") and e.get("pmk")
        ]

    def keys_list(self) -> dict[str, Any]:
        # Never return the key material, only which SSIDs we hold a key for.
        return {"keys": [{"ssid": k["ssid"]} for k in self._read_keys()]}

    def keys_add(self, ssid: Any, passphrase: Any) -> dict[str, Any]:
        if not isinstance(ssid, str) or not 1 <= len(ssid) <= 32:
            raise HelperError("invalid", "SSID must be 1–32 characters")
        if not isinstance(passphrase, str) or not 8 <= len(passphrase) <= 63:
            raise HelperError("invalid", "a WPA2 passphrase is 8–63 characters")
        if not passphrase.isascii():
            raise HelperError("invalid", "the passphrase must be ASCII")
        # Derive and store only the PMK; the passphrase is not kept on disk.
        pmk = hashlib.pbkdf2_hmac(
            "sha1", passphrase.encode(), ssid.encode(), 4096, 32
        ).hex()
        keys = [k for k in self._read_keys() if k["ssid"] != ssid]
        keys.append({"ssid": ssid, "pmk": pmk})
        self._write_keys(keys)
        log.info("stored a WPA key for an SSID")  # no SSID/secret in the log
        return self.keys_list()

    def keys_remove(self, ssid: Any) -> dict[str, Any]:
        if not isinstance(ssid, str):
            raise HelperError("invalid", "ssid required")
        keys = [k for k in self._read_keys() if k["ssid"] != ssid]
        self._write_keys(keys)
        return self.keys_list()

    def _write_keys(self, keys: list[dict[str, str]]) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._keys_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(keys, indent=1))
        tmp.chmod(0o600)
        tmp.replace(self._keys_path)

    def _decrypt_opts(self) -> list[str]:
        """tshark options to decrypt our own WPA2 traffic with stored PMKs.
        Harmless when no key matches; needs the 4-way handshake in the capture
        for a session to be decryptable."""
        keys = self._read_keys()
        if not keys:
            return []
        opts = ["-o", "wlan.enable_decryption:TRUE"]
        for k in keys:
            opts += ["-o", f'uat:80211_keys:"wpa-psk","{k["pmk"]}"']
        return opts

    # -------------------------------------------------- owned assets register

    @property
    def _owned_path(self) -> Path:
        return self.cfg.state_dir / "owned.json"

    def _read_owned(self) -> list[dict[str, str]]:
        try:
            data = json.loads(self._owned_path.read_text())
        except (OSError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        out = []
        for e in data:
            if (
                isinstance(e, dict)
                and e.get("kind") in ("mac", "ssid")
                and e.get("value")
            ):
                out.append(
                    {
                        "kind": e["kind"],
                        "value": e["value"],
                        "label": e.get("label", ""),
                    }
                )
        return out

    def owned_list(self) -> dict[str, Any]:
        """The devices/APs/SSIDs the operator has designated as their own, so
        the UI can mark them and they can dig in with confidence."""
        return {"owned": self._read_owned()}

    def owned_add(self, kind: Any, value: Any, label: Any = "") -> dict[str, Any]:
        if kind not in ("mac", "ssid"):
            raise HelperError("invalid", "kind must be mac or ssid")
        if not isinstance(value, str) or not value:
            raise HelperError("invalid", "a value is required")
        if kind == "mac":
            value = value.strip().lower()
            if not re.fullmatch(r"[0-9a-f:]{17}", value):
                raise HelperError("invalid", "mac must be a MAC address")
        else:
            value = value.strip()
            if not 1 <= len(value) <= 32:
                raise HelperError("invalid", "ssid must be 1–32 characters")
        label = (label or "").strip()[:64] if isinstance(label, str) else ""
        owned = [
            o
            for o in self._read_owned()
            if not (o["kind"] == kind and o["value"] == value)
        ]
        owned.append({"kind": kind, "value": value, "label": label})
        self._write_owned(owned)
        return self.owned_list()

    def owned_remove(self, kind: Any, value: Any) -> dict[str, Any]:
        if not isinstance(value, str):
            raise HelperError("invalid", "value required")
        v = value.strip().lower() if kind == "mac" else value.strip()
        owned = [
            o for o in self._read_owned() if not (o["kind"] == kind and o["value"] == v)
        ]
        self._write_owned(owned)
        return self.owned_list()

    def _write_owned(self, owned: list[dict[str, str]]) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._owned_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(owned, indent=1))
        tmp.chmod(0o600)
        tmp.replace(self._owned_path)

    def devices(self, name: Any) -> dict[str, Any]:
        """What the devices in a capture claim to be: vendor (OUI) and whether
        the MAC is randomised, advertised/probed SSIDs, WPS model/manufacturer,
        Wi-Fi generation and AP security, and — on open networks only — DHCP and
        NetBIOS hostnames. Passive; management-frame data reads even on
        encrypted networks, payload data only when unencrypted."""
        if not isinstance(name, str) or not _CAPTURE_RE.match(name):
            raise HelperError("invalid", "device read needs a .pcap or .pcapng")
        tool = self._which("tshark")
        if not tool:
            raise HelperError(
                "failed",
                "tshark is not installed; add it from the Wireless tools card first",
            )
        src = self.cfg.out_dir / name
        if not src.is_file():
            raise HelperError("not_found", "no such capture file")
        cmd = [tool, "-r", str(src), "-n", "-N", "m", *self._decrypt_opts(),
               "-Y", "wlan", "-T", "fields", "-E", "separator=\t",
               "-E", "occurrence=a", "-E", "aggregator=,"]  # fmt: skip
        for field in _DEVICE_FIELDS:
            cmd += ["-e", field]
        proc = self._run(cmd, 120.0)
        if proc.returncode != 0 and not proc.stdout:
            raise HelperError(
                "failed", "tshark could not read that capture",
                {"output": (proc.stderr or "").strip()[-4000:] or "(no output)"},
            )  # fmt: skip
        selves, _primary = self._self_identities()
        return self._build_devices(name, proc.stdout or "", selves)

    def _build_devices(self, name: str, out: str, selves: set[str]) -> dict[str, Any]:
        devs: dict[str, dict[str, Any]] = {}
        ap_macs: set[str] = set()
        open_seen = False

        def dev(mac: str) -> dict[str, Any]:
            d = devs.get(mac)
            if d is None:
                d = {
                    "mac": mac, "vendor": None, "random": _is_random(mac),
                    "advertised": set(), "probed": set(), "wps": {},
                    "ht": False, "vht": False, "he": False, "eht": False,
                    "security": None, "wps_enabled": False,
                    "hostname": None, "vendor_class": None, "netbios": None,
                    "mdns": set(), "user_agent": None, "ssdp": None,
                    "packets": 0,
                }  # fmt: skip
                devs[mac] = d
            d["packets"] += 1
            return d

        for line in out.splitlines()[:_INSPECT_MAX]:
            f = line.split("\t")
            f += [""] * (len(_DEVICE_FIELDS) - len(f))
            (ts, sa, sar, bssid, ssid, wname, wmanuf, wmodel, wmodeln, wserial,
             tags, exttags, akms, rsnver, host, vclass, nbios,
             dresp, dptr, dsrv, uagent, server) = f[:22]  # fmt: skip
            sa = sa.strip().lower()
            if not re.fullmatch(r"[0-9a-f:]{17}", sa):
                continue
            try:
                code = int(ts, 0) if ts else -1
            except ValueError:
                code = -1
            typ, sub = code >> 4, code & 0xF
            d = dev(sa)
            if sar and "_" in sar and not re.fullmatch(r"[0-9a-f:]{17}", sar.lower()):
                d["vendor"] = sar.split("_", 1)[0]
            tagset = set(tags.split(",")) if tags else set()
            extset = set(exttags.split(",")) if exttags else set()
            if "45" in tagset:
                d["ht"] = True
            if "191" in tagset:
                d["vht"] = True
            if "35" in extset:
                d["he"] = True
            if "108" in extset:
                d["eht"] = True
            for key, val in (("device_name", wname), ("manufacturer", wmanuf),
                             ("model_name", wmodel), ("model_number", wmodeln),
                             ("serial", wserial)):  # fmt: skip
                if val and not d["wps"].get(key):
                    d["wps"][key] = val
            text_ssid = _decode_ssid(ssid)
            if typ == 0 and sub in (8, 5):  # beacon / probe response → this is an AP
                ap_macs.add(sa)
                if text_ssid:
                    d["advertised"].add(text_ssid)
                d["security"] = _security(akms, rsnver)
                if d["wps"] or "221" in tagset:
                    d["wps_enabled"] = bool(d["wps"])
            elif typ == 0 and sub == 4 and text_ssid:  # probe request → client PNL
                d["probed"].add(text_ssid)
            if bssid and re.fullmatch(r"[0-9a-f:]{17}", bssid.lower()):
                ap_macs.add(bssid.lower())
            if host:
                d["hostname"] = host
                open_seen = True  # noqa: E702
            if vclass:
                d["vendor_class"] = vclass
                open_seen = True  # noqa: E702
            if nbios:
                d["netbios"] = nbios
                open_seen = True
            for names in (dresp, dptr, dsrv):
                for n in names.split(",") if names else ():
                    if n.lower().endswith(".local") and len(d["mdns"]) < 12:
                        d["mdns"].add(n)
                        open_seen = True
            if uagent and not d["user_agent"]:
                d["user_agent"] = uagent[:200]
                open_seen = True
            if server and not d["ssdp"]:
                d["ssdp"] = server[:200]
                open_seen = True

        for mac, d in devs.items():
            d["role"] = "ap" if mac in ap_macs else "client"
            d["self"] = mac in selves
            d["wifi_gen"] = _wifi_gen(d)
            d["advertised"] = sorted(d["advertised"])
            d["probed"] = sorted(d["probed"])
            d["mdns"] = sorted(d["mdns"])
            if d["role"] == "ap" and d["security"] is None:
                d["security"] = "open"
            d["kind"] = _classify(d)
        out_list = sorted(devs.values(), key=lambda x: x["packets"], reverse=True)
        return {
            "name": name,
            "count": len(out_list),
            "truncated": len(out_list) > _GRAPH_MAX_NODES,
            "devices": out_list[:_GRAPH_MAX_NODES],
            "open_net_data": open_seen,
        }

    def file_path(self, name: str) -> Path:
        """The on-disk path of a capture file, validated. For the agent to
        stream; raises if the name is unsafe or missing."""
        if not _FILE_RE.match(name):
            raise HelperError("invalid", "not a capture file name")
        path = self.cfg.out_dir / name
        if not path.is_file():
            raise HelperError("not_found", "no such capture file")
        return path
