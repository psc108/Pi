"""Wi-Fi radios: client, access point and monitor roles, in any combination
the radio's driver allows.

Each radio (a wiphy, named by its permanent MAC address so it survives a
replug or a wlan0/wlan1 swap) can carry up to three roles:

* client: joins a network; a NetworkManager keyfile matched by MAC address.
* ap: serves a network; a NetworkManager keyfile. On its own it uses the
  radio's own interface; next to a client it gets a virtual interface
  (`wap<id>`) and follows the client's channel, since most radios can only
  be on one channel at a time.
* monitor: a virtual interface (`wmn<id>`) NetworkManager leaves alone. On
  its own it is tuned to a chosen channel and the radio's own interface is
  taken down; next to other roles it listens on their channel.

Which combinations are allowed comes from the driver (`iw phy <phy> info`):
the interface modes it supports, the ones it can always add ("software"
modes), and its valid interface combinations.

Keyfiles and NetworkManager hold client and AP settings across reboots;
virtual interfaces and monitor mode do not survive one, so
`pimon-wifi.service` (`python -m pimon.helper.wifi reconcile`) rebuilds them
from `state_file` at boot, when a radio is plugged in, and every couple of
minutes (to keep an AP on its client's channel).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import ipaddress
import itertools
import json
import logging
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from pimon.helper import wifiprobe
from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig, WifiConfig
from pimon.helper.protocol import HelperError
from pimon.helper.wifisurvey import (
    analyse,
    merge_passes,
    parse_iw_scan,
    parse_survey_dump,
)

log = logging.getLogger("pimon.helper.wifi")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]

ROLES = ("client", "ap", "monitor")
ROLE_IFTYPE = {"client": "managed", "ap": "AP", "monitor": "monitor"}
AP_VIF = "wap"
MON_VIF = "wmn"
SYSFS = Path("/sys")
CMDLINE = Path("/proc/cmdline")
STATE_VERSION = 1
NM_WAIT_S = 30
MONITOR_WIDTHS = {"20": "HT20", "40+": "HT40+", "40-": "HT40-", "80": "80MHz"}
_RADIO_RE = re.compile(r"^[0-9a-f]{12}$")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_FREQ_RE = re.compile(r"^\s*\* (\d+(?:\.\d+)?) MHz \[(\d+)\](.*)$")
_DBM_RE = re.compile(r"\(([\d.]+) dBm\)")
_GROUP_RE = re.compile(r"#\{\s*([^}]*)\}\s*<=\s*(\d+)")
_MAX_SCAN = 200


# ---------------------------------------------------------------- parsing


def band_of(freq: float) -> str:
    if freq < 3000:
        return "2.4"
    if freq < 5925:
        return "5"
    return "6"


def _section_items(lines: list[str], start: int) -> tuple[list[str], int]:
    """Bullet items under a `\\tHeading:` line, joining wrapped lines."""
    items: list[str] = []
    i = start
    while i < len(lines):
        line = lines[i]
        if not line.startswith("\t\t") and line.strip():
            break
        text = line.strip()
        if text.startswith("* "):
            items.append(text[2:].strip())
        elif text and items:
            items[-1] += " " + text
        i += 1
    return items, i


def parse_phy_info(text: str) -> dict[str, Any]:
    """Modes, combinations and channels from `iw phy <phy> info`."""
    lines = text.splitlines()
    modes: list[str] = []
    software: list[str] = []
    combos: list[dict[str, Any]] = []
    channels: dict[int, dict[str, Any]] = {}
    i = 0
    while i < len(lines):
        head = lines[i].strip()
        if lines[i].startswith("\t") and not lines[i].startswith("\t\t"):
            if head == "Supported interface modes:":
                modes, i = _section_items(lines, i + 1)
                continue
            if head.startswith("software interface modes"):
                software, i = _section_items(lines, i + 1)
                continue
            if head == "valid interface combinations:":
                items, i = _section_items(lines, i + 1)
                combos = [c for c in map(parse_combination, items) if c["limits"]]
                continue
        m = _FREQ_RE.match(lines[i])
        if m:
            freq, chan, rest = float(m.group(1)), int(m.group(2)), m.group(3)
            dbm = _DBM_RE.search(rest)
            channels.setdefault(
                round(freq),
                {
                    "freq": round(freq),
                    "channel": chan,
                    "band": band_of(freq),
                    "max_dbm": float(dbm.group(1)) if dbm else None,
                    "disabled": "disabled" in rest,
                    # Older iw says "passive scanning" / "no IBSS" for no-IR.
                    "no_ir": "no IR" in rest or "passive scanning" in rest,
                    "radar": "radar detection" in rest,
                },
            )
        i += 1
    return {
        "modes": modes,
        "software_modes": software,
        "combinations": combos,
        "channels": sorted(channels.values(), key=lambda c: c["freq"]),
    }


def parse_combination(text: str) -> dict[str, Any]:
    limits = [
        {
            "types": [t.strip() for t in m.group(1).split(",") if t.strip()],
            "max": int(m.group(2)),
        }
        for m in _GROUP_RE.finditer(text)
    ]
    total = re.search(r"total <= (\d+)", text)
    chans = re.search(r"#channels <= (\d+)", text)
    return {
        "limits": limits,
        "total": int(total.group(1)) if total else sum(g["max"] for g in limits),
        "channels": int(chans.group(1)) if chans else 1,
        "text": text,
    }


def parse_iw_dev(text: str) -> dict[int, list[dict[str, Any]]]:
    """Interfaces per phy index from `iw dev`."""
    out: dict[int, list[dict[str, Any]]] = {}
    phy: int | None = None
    cur: dict[str, Any] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if m := re.match(r"^phy#(\d+)$", line):
            phy = int(m.group(1))
            out.setdefault(phy, [])
            cur = None
        elif line.startswith("Interface ") and phy is not None:
            cur = {"name": line.split(None, 1)[1]}
            out[phy].append(cur)
        elif line.startswith("Unnamed/non-netdev"):
            cur = None
        elif cur is not None:
            key, _, value = line.partition(" ")
            if key == "addr":
                cur["mac"] = value.lower()
            elif key == "ssid":
                cur["ssid"] = value
            elif key == "type":
                cur["type"] = value
            elif key == "channel":
                m = re.match(r"(\d+) \((\d+) MHz\)(?:, width: ([\d.]+ MHz))?", value)
                if m:
                    cur["channel"] = int(m.group(1))
                    cur["freq"] = int(m.group(2))
                    cur["width"] = m.group(3)
            elif key == "txpower":
                with contextlib.suppress(ValueError):
                    cur["txpower_dbm"] = float(value.split()[0])
    return out


def parse_iw_link(text: str) -> dict[str, Any] | None:
    if not text.startswith("Connected to"):
        return None
    link: dict[str, Any] = {"bssid": text.split()[2].lower()}
    for raw in text.splitlines()[1:]:
        key, _, value = raw.strip().partition(": ")
        if key == "SSID":
            link["ssid"] = value
        elif key == "freq":
            with contextlib.suppress(ValueError):
                link["freq"] = round(float(value))
        elif key == "signal":
            with contextlib.suppress(ValueError):
                link["signal_dbm"] = int(value.split()[0])
        elif key in ("tx bitrate", "rx bitrate"):
            with contextlib.suppress(ValueError, IndexError):
                link[key.replace(" ", "_") + "_mbps"] = float(value.split()[0])
    return link


def parse_reg_country(text: str) -> str | None:
    """The global regulatory country from `iw reg get` ("00" = world)."""
    in_global = False
    for line in text.splitlines():
        if line.strip() == "global":
            in_global = True
        elif (m := re.match(r"^country (\w\w):", line)) and (
            in_global or "global" not in text
        ):
            return m.group(1)
    return None


def nmcli_fields(line: str) -> list[str]:
    """Split one `nmcli -t -e yes` line on unescaped colons."""
    fields, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            fields.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    fields.append("".join(cur))
    return fields


def parse_scan(text: str) -> list[dict[str, Any]]:
    """`nmcli -t -e yes -f IN-USE,BSSID,SSID,CHAN,FREQ,RATE,SIGNAL,SECURITY
    device wifi list` into networks, strongest first."""
    nets = []
    for line in text.splitlines():
        f = nmcli_fields(line)
        if len(f) != 8:
            continue

        def num(s: str) -> int | None:
            m = re.match(r"\d+", s.strip())
            return int(m.group()) if m else None

        freq = num(f[4])
        nets.append(
            {
                "in_use": f[0].strip() == "*",
                "bssid": f[1].lower(),
                "ssid": f[2],
                "channel": num(f[3]),
                "freq": freq,
                "band": band_of(freq) if freq else None,
                "rate_mbps": num(f[5]),
                "signal": num(f[6]),
                "security": f[7].strip() if f[7].strip() not in ("", "--") else "",
            }
        )
    nets.sort(key=lambda n: -(n["signal"] or 0))
    return nets[:_MAX_SCAN]


def allowed_role_sets(
    modes: list[str], software: list[str], combos: list[dict[str, Any]]
) -> list[list[str]]:
    """Every non-empty set of roles the driver can run at once."""
    out = []
    for n in range(1, len(ROLES) + 1):
        for roles in itertools.combinations(ROLES, n):
            types = [ROLE_IFTYPE[r] for r in roles]
            if any(t not in modes and t not in software for t in types):
                continue
            # Software modes can always be added; the rest must fit a combination.
            hw = [t for t in types if t not in software]
            if len(hw) <= 1 or any(_fits(hw, c) for c in combos):
                out.append(list(roles))
    return out


def _fits(types: list[str], combo: dict[str, Any]) -> bool:
    if len(types) > combo["total"]:
        return False
    for t in types:
        if not any(t in g["types"] for g in combo["limits"]):
            return False
    return all(sum(t in g["types"] for t in types) <= g["max"] for g in combo["limits"])


def _laa(mac: str, n: int) -> str:
    """A locally administered address derived from the radio's (for a
    virtual interface on drivers that would give it the radio's own)."""
    octets = [int(x, 16) for x in mac.split(":")]
    octets[0] = (octets[0] | 0x02) ^ (n << 2)
    return ":".join(f"{o:02x}" for o in octets)


# ---------------------------------------------------------------- keyfiles


def _kf_escape(value: str) -> str:
    """GKeyFile string escaping (NetworkManager keyfiles)."""
    out = (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("\r", "\\r")
    )
    return "\\s" + out[1:] if out.startswith(" ") else out


def _ssid_list(ssid: str) -> str:
    # The integer-list form never needs escaping, whatever the SSID holds.
    return "".join(f"{b};" for b in ssid.encode("utf-8"))


def _kf_value(text: str, section: str, key: str) -> str | None:
    cur = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1]
        elif cur == section and s.startswith(key + "="):
            return s[len(key) + 1 :]
    return None


def conn_id(radio: str, role: str) -> str:
    return f"pimon-wifi-{radio}-{role}"


def _uuid(cid: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pimon:{cid}"))


def _security_lines(sec: str, psk_raw: str | None, ap: bool) -> list[str]:
    if sec == "open":
        return []
    lines = ["", "[wifi-security]", f"key-mgmt={sec}", f"psk={psk_raw}"]
    if ap:
        lines += ["proto=rsn", "pairwise=ccmp", "group=ccmp"]
    if sec == "sae":
        lines.append("pmf=3")  # WPA3 requires protected management frames
    return lines


def render_client(
    radio: str, mac: str, cfg: dict[str, Any], psk_raw: str | None
) -> str:
    cid = conn_id(radio, "client")
    metric = 50 if cfg["route"] == "preferred" else 700
    ip4 = cfg["ipv4"]
    lines = [
        "# Written by pimon (Wi-Fi card); edits here are replaced on next save.",
        "[connection]",
        f"id={cid}",
        f"uuid={_uuid(cid)}",
        "type=wifi",
        "autoconnect=true",
        "",
        "[match]",
        f"interface-name=!{AP_VIF}*;!{MON_VIF}*;",
        "",
        "[wifi]",
        "mode=infrastructure",
        f"ssid={_ssid_list(cfg['ssid'])}",
        f"mac-address={mac.upper()}",
        f"hidden={'true' if cfg['hidden'] else 'false'}",
        *_security_lines(cfg["security"], psk_raw, ap=False),
        "",
        "[ipv4]",
        f"method={ip4['method']}",
        f"route-metric={metric}",
    ]
    if ip4["method"] == "manual":
        gw = f",{ip4['gateway']}" if ip4.get("gateway") else ""
        lines.append(f"address1={ip4['address']}{gw}")
        if ip4.get("dns"):
            lines.append("dns=" + "".join(f"{d};" for d in ip4["dns"]))
    lines += ["", "[ipv6]", "method=auto", f"route-metric={metric}", ""]
    return "\n".join(lines)


def render_ap(
    radio: str,
    mac: str,
    cfg: dict[str, Any],
    psk_raw: str | None,
    vif: str | None,
    band: str,
    channel: int,
    autoconnect: bool,
) -> str:
    cid = conn_id(radio, "ap")
    lines = [
        "# Written by pimon (Wi-Fi card); edits here are replaced on next save.",
        "[connection]",
        f"id={cid}",
        f"uuid={_uuid(cid)}",
        "type=wifi",
        f"autoconnect={'true' if autoconnect else 'false'}",
    ]
    if vif:
        lines.append(f"interface-name={vif}")
    else:
        lines += ["", "[match]", f"interface-name=!{AP_VIF}*;!{MON_VIF}*;"]
    lines += [
        "",
        "[wifi]",
        "mode=ap",
        f"ssid={_ssid_list(cfg['ssid'])}",
        f"band={'a' if band == '5' else 'bg'}",
        *([f"channel={channel}"] if channel else []),
        *([] if vif else [f"mac-address={mac.upper()}"]),
        f"hidden={'true' if cfg['hidden'] else 'false'}",
        *_security_lines(cfg["security"], psk_raw, ap=True),
        "",
        "[ipv4]",
        f"method={cfg['ipv4']['method']}",
        f"address1={cfg['ipv4']['address']}",
        "",
        "[ipv6]",
        "method=ignore",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- validation


def _bool(v: Any, name: str) -> bool:
    if v is None:
        return False
    if not isinstance(v, bool):
        raise HelperError("invalid", f"{name} must be true or false")
    return v


def _ssid(v: Any, name: str) -> str:
    if not isinstance(v, str) or not v or "\x00" in v or len(v.encode()) > 32:
        raise HelperError("invalid", f"{name}: the network name must be 1-32 bytes")
    return v


def _psk(v: Any, name: str) -> str | None:
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise HelperError("invalid", f"{name}: passphrase must be text")
    if re.fullmatch(r"[0-9a-fA-F]{64}", v):
        return v
    if not 8 <= len(v) <= 63 or not all(" " <= c <= "~" for c in v):
        raise HelperError(
            "invalid",
            f"{name}: passphrase must be 8-63 printable ASCII characters "
            "(or 64 hex digits)",
        )
    return v


def _choice(v: Any, options: Sequence[str], name: str, default: str) -> str:
    v = default if v is None else v
    if v not in options:
        raise HelperError("invalid", f"{name} must be one of {', '.join(options)}")
    return v  # type: ignore[no-any-return]


def _channel(v: Any, name: str) -> int:
    if v is None:
        return 0
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 233:
        raise HelperError("invalid", f"{name} must be a channel number (0 = auto)")
    return v


class Wifi:
    def __init__(
        self,
        cfg: WifiConfig,
        runner: Runner,
        sysfs: Path = SYSFS,
        cmdline: Path = CMDLINE,
        which: Callable[[str], str | None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._run_cmd = runner
        self.sysfs = sysfs
        self.cmdline = cmdline
        path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        self._which = which or (lambda name: shutil.which(name, path=path))
        self._sleep = sleep
        # Set by the Helper to Kismet's claim lookup: the radio id Kismet has
        # taken over for capture, or None. The Wi-Fi card leaves it alone.
        self.capture_claim: Callable[[], str | None] = lambda: None

    # ------------------------------------------------------------ commands

    def _run(
        self, cmd: Sequence[str], timeout: float = 30.0
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._run_cmd(cmd, timeout)
        except FileNotFoundError as exc:
            raise HelperError("failed", f"command not found: {cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise HelperError(
                "timeout", f"{' '.join(cmd)} timed out after {timeout:.0f}s"
            ) from exc

    def _must(self, cmd: Sequence[str], timeout: float = 30.0) -> str:
        proc = self._run(cmd, timeout)
        if proc.returncode != 0:
            out = "\n".join(p.strip() for p in (proc.stdout, proc.stderr) if p.strip())
            raise HelperError(
                "failed", f"{' '.join(cmd)} exited {proc.returncode}", {"output": out}
            )
        return proc.stdout

    def _try(self, cmd: Sequence[str], timeout: float = 30.0) -> str | None:
        with contextlib.suppress(HelperError):
            proc = self._run(cmd, timeout)
            if proc.returncode == 0:
                return proc.stdout
        return None

    def _nm_running(self) -> bool:
        if not self._which("nmcli"):
            return False
        out = self._try(["nmcli", "-t", "-f", "RUNNING", "general"], 10.0)
        return (out or "").strip() == "running"

    # ------------------------------------------------------------ state

    def _state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.cfg.state_file.read_text())
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError) as exc:
            log.error("ignoring unreadable %s: %s", self.cfg.state_file, exc)
            data = {}
        radios = data.get("radios") if isinstance(data, dict) else None
        return {
            "version": STATE_VERSION,
            "radios": radios if isinstance(radios, dict) else {},
        }

    def _keyfile(self, radio: str, role: str) -> Path:
        return self.cfg.nm_connections_dir / f"{conn_id(radio, role)}.nmconnection"

    @staticmethod
    def _read(path: Path) -> bytes | None:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    @staticmethod
    def _write(path: Path, data: bytes | None, mode: int = 0o600) -> None:
        if data is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.pimon-tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
        try:
            os.write(fd, data)
            os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)

    # ------------------------------------------------------------ inventory

    def _sys(self, path: Path) -> str | None:
        try:
            return path.read_text().strip()
        except OSError:
            return None

    def _hardware(self, phy_dir: Path) -> dict[str, Any]:
        dev = phy_dir / "device"
        hw: dict[str, Any] = {"driver": None, "bus": None, "usb": None}
        with contextlib.suppress(OSError):
            hw["driver"] = (dev / "driver").resolve(strict=True).name
        with contextlib.suppress(OSError):
            hw["bus"] = (dev / "subsystem").resolve(strict=True).name
        if hw["bus"] == "usb":
            # The radio is a USB interface (1-1:1.0); the device is its parent.
            with contextlib.suppress(OSError):
                usb = dev.resolve(strict=True).parent
                speed = self._sys(usb / "speed")
                hw["usb"] = {
                    "port": usb.name,
                    "vendor_id": self._sys(usb / "idVendor"),
                    "product_id": self._sys(usb / "idProduct"),
                    "manufacturer": self._sys(usb / "manufacturer"),
                    "product": self._sys(usb / "product"),
                    "speed_mbps": int(float(speed)) if speed else None,
                    "usb_version": self._sys(usb / "version"),
                }
        rfkill = None
        for rf in sorted(phy_dir.glob("rfkill*")):
            rfkill = {
                "soft": self._sys(rf / "soft") == "1",
                "hard": self._sys(rf / "hard") == "1",
            }
            break
        hw["rfkill"] = rfkill
        return hw

    def inventory(self) -> list[dict[str, Any]]:
        """Every radio with its capabilities and current interfaces."""
        base = self.sysfs / "class" / "ieee80211"
        try:
            phys = sorted(p for p in base.iterdir())
        except OSError:
            return []
        devs = parse_iw_dev(self._try(["iw", "dev"], 15.0) or "")
        radios = []
        for phy_dir in phys:
            mac = (self._sys(phy_dir / "macaddress") or "").lower()
            index = self._sys(phy_dir / "index")
            if not re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
                continue
            rid = mac.replace(":", "")
            info = parse_phy_info(
                self._try(["iw", "phy", phy_dir.name, "info"], 15.0) or ""
            )
            ifaces = devs.get(int(index), []) if index and index.isdigit() else []
            short = rid[-6:]
            for i in ifaces:
                i["vif"] = (
                    "ap"
                    if i["name"] == AP_VIF + short
                    else "monitor" if i["name"] == MON_VIF + short else None
                )
            primary = next((i for i in ifaces if i["vif"] is None), None)
            radios.append(
                {
                    "id": rid,
                    "phy": phy_dir.name,
                    "mac": mac,
                    **self._hardware(phy_dir),
                    **info,
                    "allowed": allowed_role_sets(
                        info["modes"], info["software_modes"], info["combinations"]
                    ),
                    "multi_channel": max(
                        (c["channels"] for c in info["combinations"]), default=1
                    ),
                    "interfaces": ifaces,
                    "primary": primary["name"] if primary else None,
                }
            )
        return radios

    def _radio(self, radios: list[dict[str, Any]], rid: Any) -> dict[str, Any]:
        if not isinstance(rid, str) or not _RADIO_RE.match(rid):
            raise HelperError("invalid", "radio must be its 12-hex-digit MAC address")
        radio = next((r for r in radios if r["id"] == rid), None)
        if radio is None:
            raise HelperError("not_found", f"no Wi-Fi radio {rid} on this node")
        return radio

    # ------------------------------------------------------------ status

    def _active_connections(self) -> dict[str, str]:
        out = self._try(
            [
                "nmcli",
                "-t",
                "-e",
                "yes",
                "-f",
                "NAME,DEVICE",
                "connection",
                "show",
                "--active",
            ],
            10.0,
        )
        active = {}
        for line in (out or "").splitlines():
            f = nmcli_fields(line)
            if len(f) == 2:
                active[f[0]] = f[1]
        return active

    def _nm_devices(self) -> dict[str, str]:
        out = self._try(
            ["nmcli", "-t", "-e", "yes", "-f", "DEVICE,STATE", "device"], 10.0
        )
        states = {}
        for line in (out or "").splitlines():
            f = nmcli_fields(line)
            if len(f) == 2:
                states[f[0]] = f[1]
        return states

    def _addresses(self) -> dict[str, list[str]]:
        try:
            data = json.loads(self._try(["ip", "-j", "addr"], 10.0) or "[]")
        except ValueError:
            return {}
        out: dict[str, list[str]] = {}
        for link in data if isinstance(data, list) else []:
            addrs = [
                f"{a['local']}/{a['prefixlen']}"
                for a in link.get("addr_info", [])
                if a.get("family") in ("inet", "inet6") and a.get("scope") != "link"
            ]
            out[str(link.get("ifname"))] = addrs
        return out

    def _default_route_dev(self) -> str | None:
        """The interface of the lowest-metric IPv4 default route."""
        try:
            routes = json.loads(
                self._try(["ip", "-j", "route", "show", "default"], 10.0) or "[]"
            )
        except ValueError:
            return None
        best = None
        for r in routes if isinstance(routes, list) else []:
            if not r.get("dev"):
                continue
            metric = r.get("metric", 0)
            if best is None or metric < best[0]:
                best = (metric, r["dev"])
        return best[1] if best else None

    def _boot_country(self) -> str | None:
        text = self._sys(self.cmdline) or ""
        m = re.search(r"cfg80211\.ieee80211_regdom=(\w\w)\b", text)
        return m.group(1).upper() if m else None

    def _public_config(self, entry: dict[str, Any] | None) -> dict[str, Any]:
        if not entry:
            return {}
        out = {}
        for role in ROLES:
            if isinstance(entry.get(role), dict):
                cfg = {k: v for k, v in entry[role].items() if k != "psk"}
                out[role] = cfg
        return out

    def status(self) -> dict[str, Any]:
        nm = self._nm_running()
        radios = self.inventory()
        state = self._state()
        active = self._active_connections() if nm else {}
        devstates = self._nm_devices() if nm else {}
        addrs = self._addresses()
        route_dev = self._default_route_dev()
        claimed = self.capture_claim()
        for radio in radios:
            entry = state["radios"].get(radio["id"])
            radio["config"] = self._public_config(entry)
            radio["captured_by"] = "kismet" if radio["id"] == claimed else None
            for role in ("client", "ap"):
                if role in radio["config"]:
                    cid = conn_id(radio["id"], role)
                    radio["config"][role]["active"] = cid in active
                    radio["config"][role]["has_psk"] = (
                        radio["config"][role].get("security") != "open"
                        and self._read(self._keyfile(radio["id"], role)) is not None
                    )
            for i in radio["interfaces"]:
                i["nm_state"] = devstates.get(i["name"])
                i["addresses"] = addrs.get(i["name"], [])
                i["default_route"] = i["name"] == route_dev
                if i.get("type") == "managed":
                    i["link"] = parse_iw_link(
                        self._try(["iw", "dev", i["name"], "link"], 10.0) or ""
                    )
                elif i.get("type") == "AP":
                    dump = self._try(["iw", "dev", i["name"], "station", "dump"], 10.0)
                    i["stations"] = (dump or "").count("Station ")
            if not nm:
                radio["allowed"] = [r for r in radio["allowed"] if r == ["monitor"]]
        reg = self._try(["iw", "reg", "get"], 10.0)
        return {
            "configured": True,
            "tools": {
                "iw": bool(self._which("iw")),
                "nmcli": bool(self._which("nmcli")),
                "dnsmasq": bool(self._which("dnsmasq")),
            },
            "networkmanager": nm,
            "country": parse_reg_country(reg or ""),
            "boot_country": self._boot_country(),
            "saved_country": self._saved_country(),
            "default_route_dev": route_dev,
            "radios": radios,
        }

    def _saved_country(self) -> str | None:
        text = self._sys(self.cfg.country_file) or ""
        m = re.search(r"ieee80211_regdom=(\w\w)\b", text)
        return m.group(1) if m else None

    # ------------------------------------------------------------ scan

    def _scan_iface(self, rid: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        radio = self._radio(self.inventory(), rid)
        prim = next(
            (i for i in radio["interfaces"] if i["name"] == radio["primary"]), None
        )
        if prim is None or prim.get("type") != "managed":
            raise HelperError(
                "conflict",
                "scanning needs the radio's own interface in client mode or idle "
                "(it is an access point or in monitor mode: turn those roles off "
                "to survey)",
            )
        return radio, prim

    def scan(self, rid: Any) -> dict[str, Any]:
        if not self._nm_running():
            raise HelperError("failed", "scanning needs NetworkManager running")
        radio, prim = self._scan_iface(rid)
        cmd = [
            "nmcli", "-t", "-e", "yes", "-f",
            "IN-USE,BSSID,SSID,CHAN,FREQ,RATE,SIGNAL,SECURITY",
            "device", "wifi", "list", "ifname", prim["name"], "--rescan", "yes",
        ]  # fmt: skip
        return {
            "radio": radio["id"],
            "interface": prim["name"],
            "networks": parse_scan(self._must(cmd, 45.0)),
            "at": time.time(),
        }

    def _iw_scan(self, iface: str) -> str:
        """One full scan; the kernel refuses while another scan is running
        (NetworkManager scans in the background), so retry briefly."""
        last = ""
        for _ in range(6):
            proc = self._run(["iw", "dev", iface, "scan"], 40.0)
            if proc.returncode == 0:
                return proc.stdout
            last = (proc.stderr or proc.stdout).strip()
            if "busy" not in last.lower() and "-16" not in last:
                break
            self._sleep(2.0)
        raise HelperError("failed", f"scan on {iface} failed", {"output": last})

    def survey(self, rid: Any, passes: Any = 3) -> dict[str, Any]:
        """Scan every channel several times and recommend channels per role."""
        if (
            isinstance(passes, bool)
            or not isinstance(passes, int)
            or not 1 <= passes <= 6
        ):
            raise HelperError("invalid", "passes must be 1-6")
        radio, prim = self._scan_iface(rid)
        flags = self._sys(self.sysfs / "class" / "net" / prim["name"] / "flags")
        if flags and not int(flags, 16) & 0x1:  # IFF_UP: scanning needs it up
            self._must(["ip", "link", "set", prim["name"], "up"])
        started = time.time()
        results = []
        for n in range(passes):
            if n:
                self._sleep(1.0)
            results.append(parse_iw_scan(self._iw_scan(prim["name"])))
        nets = merge_passes(results)
        survey = parse_survey_dump(
            self._try(["iw", "dev", prim["name"], "survey", "dump"], 15.0) or ""
        )
        found = [len(r) for r in results]
        log.info("survey on %s: %d networks over %d passes %s",
                 prim["name"], len(nets), passes, found)  # fmt: skip
        return {
            "radio": radio["id"],
            "interface": prim["name"],
            "passes": passes,
            "found_per_pass": found,
            "networks": nets,
            **analyse(radio["channels"], nets, survey),
            "at": time.time(),
            "took_s": round(time.time() - started, 1),
        }

    # ------------------------------------------------------- active probe

    def probe(self, request: dict[str, Any]) -> dict[str, Any]:
        """Identify a device by joining its OPEN network and asking it directly:
        the HTTP banner on its gateway, its UPnP/SSDP description and mDNS
        records. Active — it associates, runs DHCP and sends those queries — so
        it is admin-only, open networks only, and refuses the node's own uplink
        radio without force. Always disconnects and restores on the way out."""
        ssid = request.get("ssid")
        if not isinstance(ssid, str) or not 1 <= len(ssid) <= 32:
            raise HelperError("invalid", "probe needs the open network's SSID")
        bssid = request.get("bssid")
        if bssid is not None and (
            not isinstance(bssid, str)
            or not re.fullmatch(r"[0-9a-f:]{17}", bssid.lower())
        ):
            raise HelperError("invalid", "bssid must be a MAC address")
        if not self._nm_running():
            raise HelperError("failed", "probing needs NetworkManager running")
        rid = request.get("radio")
        if self.capture_claim() == rid:
            raise HelperError(
                "conflict", "Kismet is capturing on this radio; stop it first"
            )
        radio, prim = self._scan_iface(rid)  # managed primary; same UI conflict
        iface = prim["name"]
        if self._default_route_dev() == iface and not request.get("force"):
            raise HelperError(
                "conflict",
                f"{iface} carries this node's default route; joining another "
                "network to probe would cut the node. Use a separate adapter, "
                "or confirm to go ahead.",
                {"needs_force": True},
            )
        tmp = f"pimon-probe-{radio['id'][-6:]}"
        prev = [n for n, dev in self._active_connections().items() if dev == iface]
        log.info(
            "active probe: joining an open network on %s to identify a device", iface
        )
        result: dict[str, Any] = {"ssid": ssid, "interface": iface, "connected": False}
        try:
            self._probe_connect(iface, ssid, bssid, tmp)
            gw, ip = self._probe_ipv4(iface)
            result.update(connected=True, gateway=gw, our_ip=ip)
            result["findings"] = wifiprobe.collect(
                gw,
                fetch_http=lambda h: self._http_banner(h),
                discover_ssdp=lambda: self._ssdp_locations(iface),
                fetch_url=lambda u: self._fetch_url(u),
                browse_mdns=lambda: self._avahi_browse(iface),
            )
        finally:
            self._probe_teardown(iface, tmp, prev)
        result["at"] = time.time()
        return result

    def _probe_connect(
        self, iface: str, ssid: str, bssid: str | None, name: str
    ) -> None:
        # Open networks only: no password is passed, so a secured SSID fails
        # here and we report it rather than ever prompting for a key.
        self._try(["nmcli", "connection", "delete", name], 10.0)
        cmd = [
            "nmcli",
            "device",
            "wifi",
            "connect",
            ssid,
            "ifname",
            iface,
            "name",
            name,
        ]
        if bssid:
            cmd += ["bssid", bssid]
        proc = self._run(cmd, 30.0)
        if proc.returncode != 0:
            out = ((proc.stderr or "") + (proc.stdout or "")).strip().lower()
            if (
                "secret" in out
                or "password" in out
                or "802-11-wireless-security" in out
            ):
                raise HelperError(
                    "invalid",
                    "that network is not open; this probe only joins open "
                    "networks (no passphrase is sent)",
                )
            raise HelperError(
                "failed", f"could not join {ssid}",
                {"output": (proc.stderr or proc.stdout or "").strip()[-2000:]},
            )  # fmt: skip
        # Don't let it linger or autoconnect; teardown deletes it regardless.
        self._try(
            ["nmcli", "connection", "modify", name, "connection.autoconnect", "no"],
            10.0,
        )

    def _probe_ipv4(self, iface: str) -> tuple[str | None, str | None]:
        out = (
            self._try(
                ["nmcli", "-g", "IP4.GATEWAY,IP4.ADDRESS", "device", "show", iface],
                15.0,
            )
            or ""
        )
        lines = [p.strip() for p in out.splitlines()]
        gw = lines[0] if lines and lines[0] else None
        ip = lines[1] if len(lines) > 1 and lines[1] else None
        if not gw and not ip:
            raise HelperError(
                "failed", "joined the network but got no IPv4 address (no DHCP?)"
            )
        return gw, ip

    def _probe_teardown(self, iface: str, name: str, prev: list[str]) -> None:
        self._try(["nmcli", "connection", "down", name], 15.0)
        self._try(["nmcli", "connection", "delete", name], 15.0)
        for cid in prev:  # best-effort: bring back what was on the interface
            self._try(["nmcli", "connection", "up", cid, "ifname", iface], 20.0)

    def _http_banner(self, ip: str) -> dict[str, Any] | None:
        for scheme in ("http", "https"):
            host = f"[{ip}]" if ":" in ip else ip
            url = f"{scheme}://{host}/"
            try:
                ctx = ssl._create_unverified_context() if scheme == "https" else None
                req = urllib.request.Request(url, headers={"User-Agent": "pimon-probe"})
                with urllib.request.urlopen(
                    req, timeout=5, context=ctx
                ) as r:  # noqa: S310
                    body = r.read(65536).decode("utf-8", "replace")
                    return {
                        "url": r.geturl(),
                        "status": getattr(r, "status", None),
                        "server": r.headers.get("Server"),
                        "title": wifiprobe.html_title(body),
                    }
            except Exception:  # noqa: BLE001 - any failure just means no banner
                continue
        return None

    def _fetch_url(self, url: str) -> bytes | None:
        if not url.lower().startswith(("http://", "https://")):
            return None
        try:
            ctx = ssl._create_unverified_context() if url.startswith("https") else None
            req = urllib.request.Request(url, headers={"User-Agent": "pimon-probe"})
            with urllib.request.urlopen(req, timeout=5, context=ctx) as r:  # noqa: S310
                return r.read(131072)
        except Exception:  # noqa: BLE001
            return None

    def _ssdp_locations(self, iface: str, timeout: float = 3.0) -> list[str]:
        msg = (
            b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
            b'MAN: "ssdp:discover"\r\nMX: 2\r\nST: ssdp:all\r\n\r\n'
        )
        locations: list[str] = []
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except OSError:
            return locations
        try:
            with contextlib.suppress(OSError):
                sock.setsockopt(
                    socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface.encode()
                )
            sock.settimeout(timeout)
            sock.sendto(msg, ("239.255.255.250", 1900))
            end = time.time() + timeout
            while time.time() < end:
                try:
                    data, _ = sock.recvfrom(4096)
                except (TimeoutError, OSError):
                    break
                for line in data.decode("latin1").splitlines():
                    if line.lower().startswith("location:"):
                        loc = line.split(":", 1)[1].strip()
                        if loc and loc not in locations:
                            locations.append(loc)
        finally:
            sock.close()
        return locations

    def _avahi_browse(self, iface: str) -> str | None:
        if not self._which("avahi-browse"):
            return None
        return self._try(
            ["avahi-browse", "-ptrl", "-a", "--resolve", "--no-db-lookup"], 6.0
        )

    # ------------------------------------------------------------ country

    def set_country(self, country: Any) -> dict[str, Any]:
        if not isinstance(country, str) or not _COUNTRY_RE.match(country):
            raise HelperError(
                "invalid", "country must be a two-letter ISO code, e.g. GB"
            )
        self._must(["iw", "reg", "set", country], 15.0)
        self._write(
            self.cfg.country_file,
            b"# Written by pimon (Wi-Fi card)\n"
            + f"options cfg80211 ieee80211_regdom={country}\n".encode(),
            0o644,
        )
        # Raspberry Pi OS blocks Wi-Fi until a country is set.
        self._try(["rfkill", "unblock", "wlan"], 10.0)
        self._sleep(1.0)
        boot = self._boot_country()
        log.info("Wi-Fi country set to %s", country)
        return {
            "country": parse_reg_country(self._try(["iw", "reg", "get"], 10.0) or ""),
            "saved_country": country,
            "boot_country": boot,
        }

    # ------------------------------------------------------------ apply

    def _validate(
        self,
        radio: dict[str, Any],
        roles: Any,
        old: dict[str, Any],
        nm: bool,
        others: list[ipaddress.IPv4Network],
    ) -> dict[str, Any]:
        if not isinstance(roles, dict) or set(roles) - set(ROLES):
            raise HelperError(
                "invalid", f"roles must be an object with {', '.join(ROLES)}"
            )
        want = {r: roles[r] for r in ROLES if roles.get(r) is not None}
        if want and sorted(want, key=ROLES.index) not in radio["allowed"]:
            raise HelperError(
                "invalid",
                f"{radio['phy']} ({radio.get('driver') or 'unknown driver'}) "
                f"cannot run {' + '.join(want)} at once",
            )
        if not nm and ({"client", "ap"} & set(want)):
            raise HelperError("failed", "client and AP roles need NetworkManager")
        if want and radio["primary"] is None:
            raise HelperError("failed", f"{radio['phy']} has no network interface")
        out: dict[str, Any] = {}
        chans = {c["channel"]: c for c in radio["channels"] if not c["disabled"]}
        if "client" in want:
            c = want["client"]
            if not isinstance(c, dict):
                raise HelperError("invalid", "client must be an object")
            sec = _choice(
                c.get("security"),
                ("open", "wpa-psk", "sae"),
                "client security",
                "wpa-psk",
            )
            psk = _psk(c.get("psk"), "client")
            prev = old.get("client") or {}
            keep = prev.get("ssid") == c.get("ssid") and prev.get("security") != "open"
            if sec != "open" and psk is None and not keep:
                raise HelperError("invalid", "client: enter the network's passphrase")
            ip4 = c.get("ipv4") or {}
            if not isinstance(ip4, dict):
                raise HelperError("invalid", "client ipv4 must be an object")
            method = _choice(
                ip4.get("method"), ("auto", "manual"), "client ipv4 method", "auto"
            )
            ipv4: dict[str, Any] = {"method": method}
            if method == "manual":
                try:
                    iface = ipaddress.IPv4Interface(str(ip4.get("address")))
                    if iface.network.prefixlen == 32 and "/" not in str(
                        ip4.get("address")
                    ):
                        raise ValueError("needs a prefix")
                    gw = ip4.get("gateway")
                    gateway = str(ipaddress.IPv4Address(gw)) if gw else None
                    dns_in = ip4.get("dns") or []
                    if not isinstance(dns_in, list) or len(dns_in) > 3:
                        raise ValueError("up to three DNS servers")
                    dns = [str(ipaddress.IPv4Address(d)) for d in dns_in]
                except ValueError as exc:
                    raise HelperError(
                        "invalid", f"client static address: {exc}"
                    ) from exc
                ipv4.update(address=str(iface), gateway=gateway, dns=dns)
            out["client"] = {
                "ssid": _ssid(c.get("ssid"), "client"),
                "security": sec,
                "psk": psk,
                "hidden": _bool(c.get("hidden"), "client hidden"),
                "ipv4": ipv4,
                "route": _choice(
                    c.get("route"), ("backup", "preferred"), "client route", "backup"
                ),
            }
        if "ap" in want:
            a = want["ap"]
            if not isinstance(a, dict):
                raise HelperError("invalid", "ap must be an object")
            sec = _choice(
                a.get("security"), ("wpa-psk", "sae", "open"), "AP security", "wpa-psk"
            )
            psk = _psk(a.get("psk"), "AP")
            had = (old.get("ap") or {}).get("security", "open") != "open"
            if sec != "open" and psk is None and not had:
                raise HelperError(
                    "invalid", "AP: choose a passphrase (8-63 characters)"
                )
            band = _choice(a.get("band"), ("2.4", "5"), "AP band", "2.4")
            channel = _channel(a.get("channel"), "AP channel")
            usable = [
                c
                for c in chans.values()
                if c["band"] == band and not c["no_ir"] and not c["radar"]
            ]
            if not usable:
                raise HelperError(
                    "invalid",
                    f"no {band} GHz channel allows an access point here "
                    "(is the Wi-Fi country set?)",
                )
            if channel and channel not in {c["channel"] for c in usable}:
                raise HelperError(
                    "invalid",
                    f"channel {channel} cannot host an access point here "
                    f"(allowed: {', '.join(str(c['channel']) for c in usable)})",
                )
            ip4 = a.get("ipv4") or {}
            if not isinstance(ip4, dict):
                raise HelperError("invalid", "AP ipv4 must be an object")
            method = _choice(
                ip4.get("method"), ("shared", "manual"), "AP ipv4 method", "shared"
            )
            try:
                iface = ipaddress.IPv4Interface(
                    str(ip4.get("address") or "10.42.0.1/24")
                )
            except ValueError as exc:
                raise HelperError("invalid", f"AP address: {exc}") from exc
            if not iface.network.is_private or not 8 <= iface.network.prefixlen <= 30:
                raise HelperError(
                    "invalid", "AP address must be a private network, /8 to /30"
                )
            if iface.ip in (
                iface.network.network_address,
                iface.network.broadcast_address,
            ):
                raise HelperError("invalid", "AP address must be a host address")
            clash = next((n for n in others if n.overlaps(iface.network)), None)
            if clash:
                raise HelperError(
                    "invalid",
                    f"AP network {iface.network} overlaps {clash} on this node",
                )
            if method == "shared" and not self._which("dnsmasq"):
                raise HelperError(
                    "failed",
                    "sharing the connection needs dnsmasq (apt install dnsmasq-base)",
                )
            out["ap"] = {
                "ssid": _ssid(a.get("ssid"), "AP"),
                "security": sec,
                "psk": psk,
                "hidden": _bool(a.get("hidden"), "AP hidden"),
                "band": band,
                "channel": channel,
                "ipv4": {"method": method, "address": str(iface)},
            }
        if "monitor" in want:
            m = want["monitor"]
            if not isinstance(m, dict):
                raise HelperError("invalid", "monitor must be an object")
            channel = _channel(m.get("channel"), "monitor channel") or 1
            width = _choice(
                m.get("width"), tuple(MONITOR_WIDTHS), "monitor width", "20"
            )
            ch = chans.get(channel)
            if ch is None:
                raise HelperError("invalid", f"channel {channel} is not available here")
            if width == "80" and ch["band"] == "2.4":
                raise HelperError("invalid", "80 MHz needs a 5 GHz channel")
            out["monitor"] = {"channel": channel, "width": width}
        return out

    def apply(self, request: dict[str, Any]) -> dict[str, Any]:
        if isinstance(request.get("radio"), str) and (
            self.capture_claim() == request["radio"]
        ):
            raise HelperError(
                "conflict",
                "Kismet is capturing on this radio; stop the capture before "
                "changing its Wi-Fi roles",
            )
        radios = self.inventory()
        radio = self._radio(radios, request.get("radio"))
        rid = radio["id"]
        nm = self._nm_running()
        state = self._state()
        old = state["radios"].get(rid) or {}
        addrs = self._addresses()
        mine = {i["name"] for i in radio["interfaces"]}
        others = []
        for ifname, lst in addrs.items():
            if ifname in mine or ifname == "lo":
                continue
            for a in lst:
                with contextlib.suppress(ValueError):
                    net = ipaddress.ip_interface(a).network
                    if isinstance(net, ipaddress.IPv4Network):
                        others.append(net)
        new = self._validate(radio, request.get("roles"), old, nm, others)

        route_dev = self._default_route_dev()
        old_c, new_c = old.get("client"), new.get("client")
        client_same = old_c == (
            {k: v for k, v in new_c.items() if k != "psk"}
            if new_c and new_c["psk"] is None
            else new_c
        )
        if (
            route_dev
            and route_dev in mine
            and not request.get("force")
            and not client_same
        ):
            raise HelperError(
                "conflict",
                f"{route_dev} carries this node's default route; changing its client "
                "settings can cut the node (and this dashboard) off. "
                "Confirm to go ahead.",
                {"needs_force": True},
            )

        paths = [
            self.cfg.state_file,
            self.cfg.nm_conf_file,
            self._keyfile(rid, "client"),
            self._keyfile(rid, "ap"),
        ]
        snapshot = {p: self._read(p) for p in paths}
        was_active = set(self._active_connections()) if nm else set()

        try:
            changed = self._write_roles(radio, new, state, snapshot)
            if nm:
                self._must(["nmcli", "connection", "reload"], 30.0)
            notes: list[str] = []
            self._reconcile_radio(radio, new, notes, follow=False)
            if "client" in new and (
                changed["client"] or conn_id(rid, "client") not in was_active
            ):
                self._up(conn_id(rid, "client"))
            if "ap" in new:
                if "client" in new:
                    self._follow(radio, new, notes, force_up=changed["ap"])
                elif changed["ap"] or conn_id(rid, "ap") not in was_active:
                    self._up(conn_id(rid, "ap"))
        except HelperError as exc:
            log.error("Wi-Fi change on %s failed (%s); rolling back", rid, exc.message)
            recovery = self._rollback(rid, snapshot, was_active, nm)
            raise HelperError(
                "failed",
                f"{exc.message}; the previous Wi-Fi settings were restored",
                {**exc.detail, "rolled_back": True, "recovery": recovery},
            ) from exc
        log.info("Wi-Fi radio %s now: %s", rid, ", ".join(new) or "no roles")
        return {"radio": rid, "roles": list(new), "notes": notes}

    def _write_roles(
        self,
        radio: dict[str, Any],
        new: dict[str, Any],
        state: dict[str, Any],
        snapshot: dict[Path, bytes | None],
    ) -> dict[str, bool]:
        rid, mac = radio["id"], radio["mac"]
        changed = {"client": False, "ap": False}
        for role in ("client", "ap"):
            path = self._keyfile(rid, role)
            old_raw = snapshot[path].decode() if snapshot[path] else ""
            cfg = new.get(role)
            if cfg is None:
                data = None
            else:
                if cfg["security"] == "open":
                    psk_raw = None
                elif cfg["psk"] is not None:
                    psk_raw = _kf_escape(cfg["psk"])
                else:
                    psk_raw = _kf_value(old_raw, "wifi-security", "psk")
                    if not psk_raw:
                        raise HelperError("invalid", f"{role}: enter the passphrase")
                if role == "client":
                    text = render_client(rid, mac, cfg, psk_raw)
                else:
                    combo = "client" in new
                    band, channel = cfg["band"], cfg["channel"]
                    if combo:
                        # Keep the channel the AP last followed, if any.
                        b = _kf_value(old_raw, "wifi", "band")
                        ch = _kf_value(old_raw, "wifi", "channel")
                        if b and ch and ch.isdigit():
                            band, channel = ("5" if b == "a" else "2.4"), int(ch)
                    text = render_ap(
                        rid, mac, cfg, psk_raw,
                        vif=AP_VIF + rid[-6:] if combo else None,
                        band=band, channel=channel, autoconnect=not combo,
                    )  # fmt: skip
                data = text.encode()
            changed[role] = data != snapshot[path]
            self._write(path, data)
        if new:
            state["radios"][rid] = {
                role: {k: v for k, v in cfg.items() if k != "psk"}
                for role, cfg in new.items()
            }
        else:
            state["radios"].pop(rid, None)
        self._write(self.cfg.state_file, json.dumps(state, indent=1).encode(), 0o600)
        self._write_nm_conf(state)
        return changed

    def _write_nm_conf(self, state: dict[str, Any]) -> bool:
        """Keep NetworkManager off monitor interfaces (and off a radio's own
        interface while only a monitor runs on it). True if it changed."""
        macs = [
            ":".join(rid[i : i + 2] for i in range(0, 12, 2))
            for rid, entry in state["radios"].items()
            if set(entry) == {"monitor"}
        ]
        devices = [f"interface-name:{MON_VIF}*"] + [f"mac:{m}" for m in macs]
        text = (
            "# Written by pimon (Wi-Fi card)\n[keyfile]\nunmanaged-devices="
            + ";".join(devices)
            + "\n"
        ).encode()
        if self._read(self.cfg.nm_conf_file) == text:
            return False
        self._write(self.cfg.nm_conf_file, text, 0o644)
        if self._nm_running():
            self._try(["nmcli", "general", "reload", "conf"], 15.0)
        return True

    def _up(self, cid: str) -> None:
        self._must(
            ["nmcli", "--wait", str(NM_WAIT_S), "connection", "up", "id", cid],
            NM_WAIT_S + 15,
        )

    def _rollback(
        self,
        rid: str,
        snapshot: dict[Path, bytes | None],
        was_active: set[str],
        nm: bool,
    ) -> dict[str, Any]:
        errors = []
        for path, data in snapshot.items():
            try:
                mode = 0o644 if path == self.cfg.nm_conf_file else 0o600
                self._write(path, data, mode)
            except OSError as exc:
                errors.append(f"{path}: {exc}")
        try:
            if nm:
                self._try(["nmcli", "general", "reload", "conf"], 15.0)
                self._try(["nmcli", "connection", "reload"], 30.0)
            radio = next((r for r in self.inventory() if r["id"] == rid), None)
            entry = self._state()["radios"].get(rid) or {}
            if radio:
                notes: list[str] = []
                self._reconcile_radio(radio, entry, notes, follow=False)
                errors.extend(notes)
            for role in ("client", "ap"):
                cid = conn_id(rid, role)
                if cid in was_active:
                    with contextlib.suppress(HelperError):
                        self._up(cid)
        except HelperError as exc:
            errors.append(exc.message)
        return {"ok": not errors, "errors": errors}

    # ------------------------------------------------- capture (Kismet) claim

    def claim_for_capture(self, rid: str) -> dict[str, Any]:
        """Free a radio for a capture tool (Kismet) to own: take down its
        pimon connections and virtual interfaces and stop NetworkManager from
        touching it, without deleting its saved roles or keyfiles. The capture
        tool puts the interface into monitor mode and hops channels itself.
        Returns the base interface it should capture from."""
        radio = self._radio(self.inventory(), rid)
        prim = radio["primary"]
        if prim is None:
            raise HelperError("failed", f"{radio['phy']} has no network interface")
        short = rid[-6:]
        for name in (AP_VIF + short, MON_VIF + short):
            if any(i["name"] == name for i in radio["interfaces"]):
                self._try(["iw", "dev", name, "del"])
        nm = self._nm_running()
        if nm:
            for role in ("client", "ap"):
                self._try(["nmcli", "connection", "down", "id", conn_id(rid, role)])
            self._try(["nmcli", "device", "set", prim, "managed", "no"])
        self._try(["ip", "link", "set", prim, "up"])
        return {"phy": radio["phy"], "interface": prim, "mac": radio["mac"]}

    def release_capture(self, rid: str) -> list[str]:
        """Give a radio back after a capture tool has let it go: hand it to
        NetworkManager again and restore its saved roles."""
        notes: list[str] = []
        radio = next((r for r in self.inventory() if r["id"] == rid), None)
        if radio is None:
            return ["the radio is no longer present"]
        if radio["primary"] and self._nm_running():
            self._try(["nmcli", "device", "set", radio["primary"], "managed", "yes"])
        entry = self._state()["radios"].get(rid) or {}
        try:
            self._reconcile_radio(radio, entry, notes, follow=False)
            for role in ("client", "ap"):
                if role in entry:
                    with contextlib.suppress(HelperError):
                        self._up(conn_id(rid, role))
            if "ap" in entry and "client" in entry:
                self._follow(radio, entry, notes)
        except HelperError as exc:
            notes.append(exc.message)
        return notes

    # ------------------------------------------------------------ reconcile

    def _reconcile_radio(
        self,
        radio: dict[str, Any],
        roles: dict[str, Any],
        notes: list[str],
        follow: bool = True,
    ) -> None:
        """Bring the radio's interfaces in line with its roles (idempotent)."""
        short = radio["id"][-6:]
        ap_vif, mon_vif = AP_VIF + short, MON_VIF + short
        want: dict[str, str] = {}
        if "ap" in roles and "client" in roles:
            want[ap_vif] = "managed"  # NetworkManager switches it to AP
        if "monitor" in roles:
            want[mon_vif] = "monitor"
        existing = {i["name"]: i for i in radio["interfaces"]}
        for name in (ap_vif, mon_vif):
            if name in existing and name not in want:
                self._must(["iw", "dev", name, "del"])
        monitor_alone = set(roles) == {"monitor"}
        primary = radio["primary"]
        nm = self._nm_running()
        if primary:
            if monitor_alone:
                if nm:
                    self._try(["nmcli", "device", "set", primary, "managed", "no"])
                self._must(["ip", "link", "set", primary, "down"])
            elif nm:
                self._try(["nmcli", "device", "set", primary, "managed", "yes"])
        for n, (name, iftype) in enumerate(want.items(), start=1):
            if name not in existing:
                self._must(
                    [
                        "iw",
                        "phy",
                        radio["phy"],
                        "interface",
                        "add",
                        name,
                        "type",
                        iftype,
                    ]
                )
                addr = (
                    self._sys(self.sysfs / "class" / "net" / name / "address") or ""
                ).lower()
                if addr == radio["mac"]:
                    self._must(
                        ["ip", "link", "set", name, "address", _laa(radio["mac"], n)]
                    )
                if iftype != "monitor" and nm:
                    self._await_nm_device(name)
            if iftype == "monitor":
                if existing.get(name, {}).get("type") not in (None, "monitor"):
                    self._must(["ip", "link", "set", name, "down"])
                    self._must(["iw", "dev", name, "set", "type", "monitor"])
                self._must(["ip", "link", "set", name, "up"])
                if monitor_alone:
                    mon = roles["monitor"]
                    self._must(
                        ["iw", "dev", name, "set", "channel", str(mon["channel"]),
                         MONITOR_WIDTHS[mon["width"]]]
                    )  # fmt: skip
                else:
                    notes.append(
                        f"monitor ({name}) listens on the channel the other roles use"
                    )
        if follow and "ap" in roles and "client" in roles:
            self._follow(radio, roles, notes)

    def _await_nm_device(self, name: str, timeout_s: float = 10.0) -> None:
        """A new interface takes NetworkManager a moment to pick up."""
        deadline = time.monotonic() + timeout_s
        while name not in self._nm_devices() and time.monotonic() < deadline:
            self._sleep(0.5)

    def _follow(
        self,
        radio: dict[str, Any],
        roles: dict[str, Any],
        notes: list[str],
        force_up: bool = False,
    ) -> None:
        """Put the AP on the client's channel (one channel per radio)."""
        rid = radio["id"]
        cid = conn_id(rid, "ap")
        path = self._keyfile(rid, "ap")
        raw = self._read(path)
        if raw is None:
            return
        text = raw.decode()
        link = (
            parse_iw_link(
                self._try(["iw", "dev", radio["primary"], "link"], 10.0) or ""
            )
            if radio["primary"]
            else None
        )
        if link and link.get("freq"):
            ch = next((c for c in radio["channels"] if c["freq"] == link["freq"]), None)
            if ch is None or ch["no_ir"] or ch["radar"] or ch["disabled"]:
                what = f"channel {ch['channel']}" if ch else f"{link['freq']} MHz"
                notes.append(
                    f"the client is on {what}, where an access point is not allowed "
                    "(radar detection / no-IR); the AP is down until it moves"
                )
                self._try(["nmcli", "connection", "down", "id", cid], 30.0)
                return
            band, channel = ch["band"], ch["channel"]
            notes.append(f"the AP follows the client on channel {channel}")
        else:
            band, channel = roles["ap"]["band"], roles["ap"]["channel"]
            notes.append("the client is not connected; the AP uses its own channel")
        new = re.sub(r"(?m)^band=.*$", f"band={'a' if band == '5' else 'bg'}", text)
        new = re.sub(r"(?m)^channel=.*\n", "", new)
        if channel:
            new = re.sub(r"(?m)^(band=.*)$", rf"\1\nchannel={channel}", new)
        moved = new != text
        if moved:
            self._write(path, new.encode())
            self._must(["nmcli", "connection", "reload"], 30.0)
        if moved or force_up or cid not in self._active_connections():
            self._up(cid)

    def reconcile(self, wait_client_s: float = 0.0) -> list[str]:
        """Rebuild every radio's virtual interfaces and monitor mode."""
        state = self._state()
        notes: list[str] = []
        self._write_nm_conf(state)
        if wait_client_s and any(
            {"client", "ap"} <= set(e) for e in state["radios"].values()
        ):
            # At boot, give the client a chance to join before placing the AP.
            deadline = time.monotonic() + wait_client_s
            while time.monotonic() < deadline:
                radios = self.inventory()
                if all(
                    parse_iw_link(self._try(["iw", "dev", r["primary"], "link"]) or "")
                    for r in radios
                    if r["primary"]
                    and {"client", "ap"} <= set(state["radios"].get(r["id"], {}))
                ):
                    break
                self._sleep(2.0)
        for radio in self.inventory():
            entry = state["radios"].get(radio["id"])
            # Radios pimon never configured are left alone entirely.
            if entry is None and not any(i["vif"] for i in radio["interfaces"]):
                continue
            try:
                self._reconcile_radio(radio, entry or {}, notes)
            except HelperError as exc:
                notes.append(f"{radio['phy']}: {exc.message}")
                log.error("reconcile %s: %s %s", radio["phy"], exc.message, exc.detail)
        return notes


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pimon.helper.wifi",
        description="Rebuild pimon's Wi-Fi virtual interfaces and monitor mode",
    )
    parser.add_argument("command", choices=["reconcile", "status"])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument(
        "--wait-client", type=float, default=0.0,
        help="seconds to wait for clients to join before placing APs (boot)",
    )  # fmt: skip
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    from pimon.common import ConfigError
    from pimon.helper.ops import run_command

    try:
        cfg = HelperConfig.load(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    if not cfg.wifi.enabled:
        log.info("Wi-Fi management is disabled in %s", args.config)
        return 0
    wifi = Wifi(cfg.wifi, run_command)
    if args.command == "status":
        json.dump(wifi.status(), sys.stdout, indent=1)
        print()
        return 0
    with _locked(cfg.backup_dir / ".lock"):
        notes = wifi.reconcile(args.wait_client)
    for note in notes:
        log.info("%s", note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
