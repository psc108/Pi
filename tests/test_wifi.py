# ruff: noqa: E501 - the iw fixtures below are verbatim command output
from __future__ import annotations

import json
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from pimon.helper.config import HelperConfig
from pimon.helper.ops import Helper
from pimon.helper.wifi import (
    Wifi,
    _kf_escape,
    allowed_role_sets,
    nmcli_fields,
    parse_iw_dev,
    parse_iw_link,
    parse_phy_info,
    parse_reg_country,
    parse_scan,
)
from pimon.hub.auth import required_role
from pimon.hub.control import WifiApplyBody, wifi_label

MT76_INFO = """\
Wiphy phy1
\twiphy index: 1
\tmax # scan SSIDs: 4
\tSupported Ciphers:
\t\t* WEP40 (00-0f-ac:1)
\t\t* CCMP-128 (00-0f-ac:4)
\tAvailable Antennas: TX 0x3 RX 0x3
\tSupported interface modes:
\t\t * IBSS
\t\t * managed
\t\t * AP
\t\t * AP/VLAN
\t\t * monitor
\t\t * mesh point
\tBand 1:
\t\tCapabilities: 0x1ff
\t\t\tRX LDPC
\t\tFrequencies:
\t\t\t* 2412.0 MHz [1] (20.0 dBm)
\t\t\t* 2437.0 MHz [6] (20.0 dBm)
\t\t\t* 2472.0 MHz [13] (20.0 dBm)
\t\t\t* 2484.0 MHz [14] (disabled)
\tBand 2:
\t\tVHT Capabilities (0x318001b0):
\t\t\tMax MPDU length: 3895
\t\tFrequencies:
\t\t\t* 5180.0 MHz [36] (23.0 dBm)
\t\t\t* 5200.0 MHz [40] (23.0 dBm)
\t\t\t* 5260.0 MHz [52] (20.0 dBm) (no IR, radar detection)
\t\t\t* 5500.0 MHz [100] (26.0 dBm) (no IR, radar detection)
\t\t\t* 5745.0 MHz [149] (disabled)
\tSupported commands:
\t\t * new_interface
\t\t * set_interface
\tsoftware interface modes (can always be added):
\t\t * AP/VLAN
\t\t * monitor
\tvalid interface combinations:
\t\t * #{ IBSS } <= 1, #{ managed, AP, mesh point } <= 2,
\t\t   total <= 2, #channels <= 1, STA/AP BI must match, radar detect widths: { 20 MHz (no HT), 20 MHz, 40 MHz, 80 MHz }

\tHT Capability overrides:
\t\t * MCS: ff ff ff ff ff ff ff ff ff ff
\tDevice supports TX status socket option.
"""

BRCM_INFO = """\
Wiphy phy0
\twiphy index: 0
\tSupported interface modes:
\t\t * IBSS
\t\t * managed
\t\t * AP
\t\t * P2P-client
\t\t * P2P-GO
\t\t * P2P-device
\tBand 1:
\t\tFrequencies:
\t\t\t* 2412 MHz [1] (20.0 dBm)
\t\t\t* 2467 MHz [12] (20.0 dBm) (no IR)
\tvalid interface combinations:
\t\t * #{ managed } <= 1, #{ P2P-device } <= 1, #{ P2P-client, P2P-GO } <= 1,
\t\t   total <= 3, #channels <= 2
\t\t * #{ managed } <= 1, #{ AP } <= 1, #{ P2P-client } <= 1, #{ P2P-device } <= 1,
\t\t   total <= 4, #channels <= 1
\tDevice supports scan flush.
"""

REG = """\
global
country GB: DFS-ETSI
\t(2400 - 2483 @ 40), (N/A, 20), (N/A)

phy#1 (self-managed)
country US: DFS-FCC
"""

MT76_MAC = "00:c0:ca:b1:23:45"
RID = "00c0cab12345"
BRCM_MAC = "dc:a6:32:01:02:03"


def test_parse_phy_info() -> None:
    info = parse_phy_info(MT76_INFO)
    assert "monitor" in info["modes"] and "AP" in info["modes"]
    assert info["software_modes"] == ["AP/VLAN", "monitor"]
    (combo,) = info["combinations"]
    assert combo["total"] == 2 and combo["channels"] == 1
    assert combo["limits"][1] == {"types": ["managed", "AP", "mesh point"], "max": 2}
    ch = {c["channel"]: c for c in info["channels"]}
    assert ch[36]["band"] == "5" and not ch[36]["radar"] and ch[36]["max_dbm"] == 23.0
    assert ch[52]["radar"] and ch[52]["no_ir"]
    assert ch[14]["disabled"] and ch[1]["band"] == "2.4"
    # "Supported commands" bullets are not channels or modes.
    assert "new_interface" not in info["modes"]


def test_allowed_role_sets() -> None:
    mt = parse_phy_info(MT76_INFO)
    assert allowed_role_sets(mt["modes"], mt["software_modes"], mt["combinations"]) == [
        ["client"], ["ap"], ["monitor"], ["client", "ap"], ["client", "monitor"],
        ["ap", "monitor"], ["client", "ap", "monitor"],
    ]  # fmt: skip
    br = parse_phy_info(BRCM_INFO)
    assert allowed_role_sets(br["modes"], br["software_modes"], br["combinations"]) == [
        ["client"], ["ap"], ["client", "ap"],
    ]  # fmt: skip
    # No combinations advertised: one role at a time.
    assert allowed_role_sets(["managed", "AP", "monitor"], [], []) == [
        ["client"], ["ap"], ["monitor"],
    ]  # fmt: skip


def test_small_parsers() -> None:
    devs = parse_iw_dev(
        "phy#1\n\tInterface wlan1\n\t\tifindex 4\n\t\taddr 00:C0:CA:B1:23:45\n"
        "\t\tssid Home Net\n\t\ttype managed\n"
        "\t\tchannel 36 (5180 MHz), width: 80 MHz, center1: 5210 MHz\n"
        "\t\ttxpower 20.00 dBm\nphy#0\n\tUnnamed/non-netdev interface\n"
        "\t\twdev 0x2\n\tInterface wlan0\n\t\ttype managed\n"
    )
    assert devs[1][0] == {
        "name": "wlan1", "mac": MT76_MAC, "ssid": "Home Net", "type": "managed",
        "channel": 36, "freq": 5180, "width": "80 MHz", "txpower_dbm": 20.0,
    }  # fmt: skip
    assert [i["name"] for i in devs[0]] == ["wlan0"]
    link = parse_iw_link(
        "Connected to aa:bb:cc:dd:ee:ff (on wlan1)\n\tSSID: Home\n\tfreq: 5180.0\n"
        "\tsignal: -52 dBm\n\ttx bitrate: 866.7 MBit/s VHT-MCS 9 80MHz\n"
    )
    assert link == {"bssid": "aa:bb:cc:dd:ee:ff", "ssid": "Home", "freq": 5180,
                    "signal_dbm": -52, "tx_bitrate_mbps": 866.7}  # fmt: skip
    assert parse_iw_link("Not connected.\n") is None
    assert parse_reg_country(REG) == "GB"
    assert parse_reg_country("country 00: DFS-UNSET\n") == "00"
    assert nmcli_fields(r"*:AA\:BB\:CC:a\\b\:c:6") == ["*", "AA:BB:CC", r"a\b:c", "6"]
    nets = parse_scan(
        r" :AA\:BB\:CC\:DD\:EE\:01:Weak:6:2437 MHz:130 Mbit/s:20:WPA2"
        "\n"
        r"*:AA\:BB\:CC\:DD\:EE\:02:Home\: 5G:36:5180 MHz:540 Mbit/s:80:WPA2 WPA3"
        "\n"
        r" :AA\:BB\:CC\:DD\:EE\:03::1:2412 MHz:54 Mbit/s:40:--"
        "\n"
    )
    assert [n["ssid"] for n in nets] == ["Home: 5G", "", "Weak"]
    assert nets[0]["in_use"] and nets[0]["band"] == "5" and nets[0]["rate_mbps"] == 540
    assert nets[1]["security"] == ""
    assert _kf_escape(" a\\b") == "\\sa\\\\b"


# ---------------------------------------------------------------- fake node


class FakeNode:
    """iw / ip / nmcli on a Pi with onboard Wi-Fi (phy0) and a USB AC1200 (phy1)."""

    def __init__(self, sysfs: Path) -> None:
        self.sysfs = sysfs
        self.calls: list[list[str]] = []
        self.ifaces: dict[int, list[dict[str, Any]]] = {
            0: [{"name": "wlan0", "type": "managed", "mac": BRCM_MAC}],
            1: [{"name": "wlan1", "type": "managed", "mac": MT76_MAC}],
        }
        self.phy_index = {"phy0": 0, "phy1": 1}
        self.phy_mac = {0: BRCM_MAC, 1: MT76_MAC}
        self.active: dict[str, str] = {}
        self.link_freq: int | None = None
        self.fail_up: set[str] = set()
        self.route_dev = "eth0"
        self.reg = "GB"

    def _iw_dev(self) -> str:
        out = []
        for phy, ifs in self.ifaces.items():
            out.append(f"phy#{phy}")
            for i in ifs:
                out.append(
                    f"\tInterface {i['name']}\n\t\taddr {i['mac']}\n\t\ttype {i['type']}"
                )
        return "\n".join(out) + "\n"

    def _iface(self, name: str) -> dict[str, Any] | None:
        return next(
            (i for ifs in self.ifaces.values() for i in ifs if i["name"] == name), None
        )

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        out, rc = "", 0
        if cmd == ["nmcli", "-t", "-f", "RUNNING", "general"]:
            out = "running\n"
        elif cmd == ["iw", "dev"]:
            out = self._iw_dev()
        elif cmd[:2] == ["iw", "phy"] and cmd[3] == "info":
            out = MT76_INFO if cmd[2] == "phy1" else BRCM_INFO
        elif cmd[:2] == ["iw", "phy"] and cmd[3:5] == ["interface", "add"]:
            idx = self.phy_index[cmd[2]]
            name, iftype = cmd[5], cmd[7]
            self.ifaces[idx].append(
                {"name": name, "type": iftype, "mac": self.phy_mac[idx]}
            )
            d = self.sysfs / "class" / "net" / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "address").write_text(self.phy_mac[idx] + "\n")
        elif cmd[:2] == ["iw", "dev"] and cmd[3:] == ["del"]:
            for ifs in self.ifaces.values():
                ifs[:] = [i for i in ifs if i["name"] != cmd[2]]
        elif cmd[:2] == ["iw", "dev"] and cmd[3:] == ["link"]:
            if self.link_freq and cmd[2] == "wlan1":
                out = f"Connected to aa:bb:cc:dd:ee:ff (on wlan1)\n\tSSID: Home\n\tfreq: {self.link_freq}\n\tsignal: -50 dBm\n"
            else:
                out = "Not connected.\n"
        elif cmd[:2] == ["iw", "dev"] and cmd[3:5] == ["set", "type"]:
            self._iface(cmd[2])["type"] = cmd[5]  # type: ignore[index]
        elif cmd[:2] == ["iw", "dev"] and cmd[3:] == ["station", "dump"]:
            out = "Station 11:22:33:44:55:66 (on wap)\n"
        elif cmd[:3] == ["iw", "reg", "get"]:
            out = REG.replace("GB", self.reg)
        elif cmd[:3] == ["iw", "reg", "set"]:
            self.reg = cmd[3]
        elif "--active" in cmd:
            out = "".join(f"{n}:{d}\n" for n, d in self.active.items())
        elif cmd[-1] == "device" and cmd[0] == "nmcli":
            out = "".join(
                f"{i['name']}:disconnected\n"
                for ifs in self.ifaces.values()
                for i in ifs
            )
        elif cmd[:3] == ["ip", "-j", "addr"]:
            out = json.dumps([
                {"ifname": "lo", "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8, "scope": "host"}]},
                {"ifname": "eth0", "addr_info": [{"family": "inet", "local": "192.168.1.182", "prefixlen": 24, "scope": "global"}]},
            ])  # fmt: skip
        elif cmd[:3] == ["ip", "-j", "route"]:
            out = json.dumps([{"dst": "default", "dev": self.route_dev, "metric": 100}])
        elif cmd[:2] == ["nmcli", "--wait"]:
            cid = cmd[-1]
            if cid in self.fail_up:
                rc, out = (
                    4,
                    "Error: Connection activation failed: Secrets were required",
                )
            else:
                self.active[cid] = "wlan1"
        elif cmd[:3] == ["nmcli", "connection", "down"]:
            self.active.pop(cmd[-1], None)
        elif cmd[:4] == ["nmcli", "-t", "-e", "yes"] and "wifi" in cmd:
            out = r"*:AA\:BB\:CC\:DD\:EE\:02:Home:36:5180 MHz:540 Mbit/s:80:WPA2" + "\n"
        return subprocess.CompletedProcess(cmd, rc, out, "")


def _make_sysfs(root: Path) -> None:
    devices = root / "devices"
    for phy, mac, driver, bus in (
        ("phy0", BRCM_MAC, "brcmfmac", "sdio"),
        ("phy1", MT76_MAC, "mt76x2u", "usb"),
    ):
        if bus == "usb":
            usb = devices / "usb2" / "2-1"
            dev = usb / "2-1:1.0"
            dev.mkdir(parents=True)
            for f, v in {"speed": "5000", "idVendor": "0e8d", "idProduct": "7612",
                         "manufacturer": "MediaTek Inc.", "product": "802.11ac WLAN",
                         "version": " 3.00"}.items():  # fmt: skip
                (usb / f).write_text(v + "\n")
        else:
            dev = devices / "mmc1" / "mmc1:0001:1"
            dev.mkdir(parents=True)
        drv = root / "bus" / bus / "drivers" / driver
        drv.mkdir(parents=True, exist_ok=True)
        (dev / "driver").symlink_to(drv)
        (dev / "subsystem").symlink_to(root / "bus" / bus)
        p = root / "class" / "ieee80211" / phy
        p.mkdir(parents=True)
        (p / "macaddress").write_text(mac + "\n")
        (p / "index").write_text(phy[-1] + "\n")
        (p / "device").symlink_to(dev)
        (p / "rfkill1").mkdir()
        (p / "rfkill1" / "soft").write_text("0\n")
        (p / "rfkill1" / "hard").write_text("0\n")


@pytest.fixture
def node(tmp_path: Path) -> tuple[Helper, FakeNode, Path]:
    sysfs = tmp_path / "sys"
    _make_sysfs(sysfs)
    etc = tmp_path / "etc"
    cfg = HelperConfig.model_validate(
        {
            "backup_dir": str(tmp_path / "backups"),
            "wifi": {
                "state_file": str(etc / "pimon" / "wifi.json"),
                "nm_connections_dir": str(etc / "nm" / "system-connections"),
                "nm_conf_file": str(etc / "nm" / "conf.d" / "90-pimon-wifi.conf"),
                "country_file": str(etc / "modprobe.d" / "pimon-wifi-country.conf"),
            },
        }
    )
    fake = FakeNode(sysfs)
    (tmp_path / "cmdline").write_text(
        "console=tty1 cfg80211.ieee80211_regdom=GB rootwait\n"
    )
    wifi = Wifi(cfg.wifi, fake, sysfs=sysfs, cmdline=tmp_path / "cmdline",
                which=lambda n: f"/usr/bin/{n}", sleep=lambda _s: None)  # fmt: skip
    helper = Helper(cfg, runner=fake, sleep=lambda _s: None, wifi=wifi)
    return helper, fake, etc


def _ok(resp: dict) -> Any:
    assert resp["ok"], resp
    return resp["result"]


def _apply(helper: Helper, roles: dict, **kw: Any) -> dict:
    return helper.handle({"op": "wifi_apply", "radio": RID, "roles": roles, **kw})


CLIENT = {"ssid": "Home", "security": "wpa-psk", "psk": "correct horse"}
AP = {"ssid": "pi-net", "security": "wpa-psk", "psk": "battery staple", "band": "5"}


def test_status_describes_radios(node: tuple[Helper, FakeNode, Path]) -> None:
    helper, _fake, _etc = node
    st = _ok(helper.handle({"op": "wifi_status"}))
    assert st["country"] == "GB" and st["boot_country"] == "GB"
    usb = next(r for r in st["radios"] if r["id"] == RID)
    assert usb["driver"] == "mt76x2u" and usb["bus"] == "usb"
    assert usb["usb"]["speed_mbps"] == 5000 and usb["usb"]["product_id"] == "7612"
    assert usb["primary"] == "wlan1" and usb["multi_channel"] == 1
    assert ["client", "ap", "monitor"] in usb["allowed"]
    onboard = next(r for r in st["radios"] if r["driver"] == "brcmfmac")
    assert ["monitor"] not in onboard["allowed"]


def test_client_writes_keyfile_and_keeps_secret(
    node: tuple[Helper, FakeNode, Path],
) -> None:
    helper, fake, etc = node
    res = _ok(_apply(helper, {"client": CLIENT}))
    assert res["roles"] == ["client"]
    kf = etc / "nm" / "system-connections" / f"pimon-wifi-{RID}-client.nmconnection"
    text = kf.read_text()
    assert stat.S_IMODE(kf.stat().st_mode) == 0o600
    assert "mac-address=00:C0:CA:B1:23:45" in text
    assert "ssid=72;111;109;101;" in text and "psk=correct horse" in text
    assert "route-metric=700" in text  # a backup to Ethernet by default
    assert [
        "nmcli",
        "--wait",
        "30",
        "connection",
        "up",
        "id",
        f"pimon-wifi-{RID}-client",
    ] in fake.calls
    state = json.loads((etc / "pimon" / "wifi.json").read_text())
    assert (
        "correct horse" not in json.dumps(state)
        and state["radios"][RID]["client"]["ssid"] == "Home"
    )
    st = _ok(helper.handle({"op": "wifi_status"}))
    cfg = next(r for r in st["radios"] if r["id"] == RID)["config"]["client"]
    assert cfg["has_psk"] and cfg["active"] and "psk" not in cfg
    # Saving again without the passphrase keeps it, and re-joins only if changed.
    fake.calls.clear()
    _ok(_apply(helper, {"client": {**CLIENT, "psk": None}}))
    assert "psk=correct horse" in kf.read_text()
    assert not any(c[:2] == ["nmcli", "--wait"] for c in fake.calls)


def test_client_needs_passphrase_for_new_network(
    node: tuple[Helper, FakeNode, Path],
) -> None:
    helper, _fake, _etc = node
    resp = _apply(helper, {"client": {"ssid": "Other", "security": "wpa-psk"}})
    assert resp["code"] == "invalid" and "passphrase" in resp["message"]


def test_client_and_ap_share_the_clients_channel(
    node: tuple[Helper, FakeNode, Path],
) -> None:
    helper, fake, etc = node
    fake.link_freq = 5180
    res = _ok(_apply(helper, {"client": CLIENT, "ap": AP}))
    assert any("channel 36" in n for n in res["notes"])
    vif = next(i for i in fake.ifaces[1] if i["name"] == "wapb12345")
    assert vif["type"] == "managed"
    # Same MAC as the radio: given a locally administered one.
    assert [
        "ip",
        "link",
        "set",
        "wapb12345",
        "address",
        "06:c0:ca:b1:23:45",
    ] in fake.calls
    ap = (
        etc / "nm" / "system-connections" / f"pimon-wifi-{RID}-ap.nmconnection"
    ).read_text()
    assert "interface-name=wapb12345" in ap and "autoconnect=false" in ap
    assert "band=a\nchannel=36" in ap and "mode=ap" in ap and "method=shared" in ap
    assert f"pimon-wifi-{RID}-ap" in fake.active
    # The client roams to channel 40: the next reconcile moves the AP.
    fake.link_freq = 5200
    notes = helper.wifi.reconcile()  # type: ignore[union-attr]
    assert (
        "channel=40"
        in (
            etc / "nm" / "system-connections" / f"pimon-wifi-{RID}-ap.nmconnection"
        ).read_text()
    )
    assert any("channel 40" in n for n in notes)
    # On a radar channel the AP cannot follow: it is taken down.
    fake.link_freq = 5260
    notes = helper.wifi.reconcile()  # type: ignore[union-attr]
    assert f"pimon-wifi-{RID}-ap" not in fake.active
    assert any("radar" in n for n in notes)


def test_failed_join_rolls_back(node: tuple[Helper, FakeNode, Path]) -> None:
    helper, fake, etc = node
    _ok(_apply(helper, {"client": CLIENT}))
    before = (etc / "pimon" / "wifi.json").read_text()
    fake.fail_up.add(f"pimon-wifi-{RID}-client")
    resp = _apply(helper, {"client": {**CLIENT, "ssid": "Typo", "psk": "wrong pass"}})
    assert resp["code"] == "failed" and "restored" in resp["message"]
    assert (
        resp["detail"]["rolled_back"]
        and "Secrets were required" in resp["detail"]["output"]
    )
    kf = etc / "nm" / "system-connections" / f"pimon-wifi-{RID}-client.nmconnection"
    assert "psk=correct horse" in kf.read_text()
    assert (etc / "pimon" / "wifi.json").read_text() == before


def test_rejects_what_the_radio_or_network_cannot_do(
    node: tuple[Helper, FakeNode, Path],
) -> None:
    helper, _fake, _etc = node
    onboard = "dca632010203"
    resp = helper.handle(
        {"op": "wifi_apply", "radio": onboard, "roles": {"monitor": {"channel": 1}}}
    )
    assert resp["code"] == "invalid" and "cannot run monitor" in resp["message"]
    resp = _apply(helper, {"ap": {**AP, "channel": 52}})
    assert (
        resp["code"] == "invalid" and "cannot host an access point" in resp["message"]
    )
    resp = _apply(
        helper,
        {"ap": {**AP, "ipv4": {"method": "shared", "address": "192.168.1.1/24"}}},
    )
    assert resp["code"] == "invalid" and "overlaps" in resp["message"]
    resp = _apply(helper, {"ap": {**AP, "psk": "short"}})
    assert resp["code"] == "invalid" and "8-63" in resp["message"]
    resp = _apply(helper, {"monitor": {"channel": 1, "width": "80"}})
    assert resp["code"] == "invalid" and "5 GHz" in resp["message"]
    resp = helper.handle({"op": "wifi_apply", "radio": "nothex", "roles": {}})
    assert resp["code"] == "invalid"


def test_changing_the_uplink_needs_confirmation(
    node: tuple[Helper, FakeNode, Path],
) -> None:
    helper, fake, _etc = node
    fake.route_dev = "wlan1"
    resp = _apply(helper, {"client": CLIENT})
    assert resp["code"] == "conflict" and resp["detail"]["needs_force"]
    _ok(_apply(helper, {"client": CLIENT}, force=True))
    # Unchanged client settings (AP added alongside) need no confirmation.
    _ok(_apply(helper, {"client": {**CLIENT, "psk": None}, "ap": AP}))


def test_monitor_alone_then_off(node: tuple[Helper, FakeNode, Path]) -> None:
    helper, fake, etc = node
    _ok(_apply(helper, {"monitor": {"channel": 36, "width": "80"}}))
    assert ["ip", "link", "set", "wlan1", "down"] in fake.calls
    assert ["iw", "dev", "wmnb12345", "set", "channel", "36", "80MHz"] in fake.calls
    conf = (etc / "nm" / "conf.d" / "90-pimon-wifi.conf").read_text()
    assert "interface-name:wmn*" in conf and f"mac:{MT76_MAC}" in conf
    _ok(_apply(helper, {}))
    assert not any(i["name"].startswith("wmn") for i in fake.ifaces[1])
    assert (
        f"mac:{MT76_MAC}"
        not in (etc / "nm" / "conf.d" / "90-pimon-wifi.conf").read_text()
    )
    assert RID not in json.loads((etc / "pimon" / "wifi.json").read_text())["radios"]
    assert ["nmcli", "device", "set", "wlan1", "managed", "yes"] in fake.calls


def test_reconcile_rebuilds_after_reboot(node: tuple[Helper, FakeNode, Path]) -> None:
    helper, fake, _etc = node
    _ok(_apply(helper, {"client": CLIENT, "monitor": {"channel": 6}}))
    fake.ifaces[1] = [i for i in fake.ifaces[1] if i["name"] == "wlan1"]  # reboot
    helper.wifi.reconcile()  # type: ignore[union-attr]
    assert any(
        i["name"] == "wmnb12345" and i["type"] == "monitor" for i in fake.ifaces[1]
    )


def test_scan_and_country(node: tuple[Helper, FakeNode, Path]) -> None:
    helper, fake, etc = node
    res = _ok(helper.handle({"op": "wifi_scan", "radio": RID}))
    assert res["interface"] == "wlan1" and res["networks"][0]["ssid"] == "Home"
    res = _ok(helper.handle({"op": "wifi_country", "country": "DE"}))
    assert res["country"] == "DE" and res["boot_country"] == "GB"
    assert (
        "ieee80211_regdom=DE"
        in (etc / "modprobe.d" / "pimon-wifi-country.conf").read_text()
    )
    assert ["rfkill", "unblock", "wlan"] in fake.calls
    assert helper.handle({"op": "wifi_country", "country": "de"})["code"] == "invalid"


def test_hub_audit_label_and_role() -> None:
    body = WifiApplyBody(roles={"client": {"ssid": "Home", "psk": "secret123"}, "ap": None,
                                "monitor": {"channel": 6}})  # fmt: skip
    label = wifi_label(body)
    assert (
        "secret" not in label and "client 'Home'" in label and "monitor ch 6" in label
    )
    assert wifi_label(WifiApplyBody(roles={})) == "all roles off"
    assert required_role("PUT", f"/api/nodes/pi-dns/wifi/radios/{RID}") == "admin"
    assert required_role("GET", "/api/nodes/pi-dns/wifi") == "viewer"


# ---------------------------------------------------------------- survey

IW_SCAN = """\
BSS aa:bb:cc:00:00:01(on wlan1) -- associated
\tlast seen: 120.5s [boottime]
\tfreq: 5180.0
\tbeacon interval: 100 TUs
\tcapability: ESS Privacy SpectrumMgmt (0x0111)
\tsignal: -48.00 dBm
\tSSID: Home
\tRSN:\t * Version: 1
\t\t * Group cipher: CCMP
\t\t * Pairwise ciphers: CCMP
\t\t * Authentication suites: PSK SAE
\tBSS Load:
\t\t * station count: 4
\t\t * channel utilisation: 51/255
\tHT operation:
\t\t * primary channel: 36
\t\t * secondary channel offset: above
\tVHT operation:
\t\t * channel width: 1 (80 MHz)
\t\t * center freq segment 1: 42
\t\t * center freq segment 2: 0
BSS aa:bb:cc:00:00:02(on wlan1)
\tfreq: 2437
\tcapability: ESS Privacy (0x0411)
\tsignal: -61.00 dBm
\tSSID: Neighbour
\tDS Parameter set: channel 6
\tRSN:\t * Version: 1
\t\t * Authentication suites: PSK
BSS aa:bb:cc:00:00:03(on wlan1)
\tfreq: 2437
\tcapability: ESS (0x0401)
\tsignal: -80.00 dBm
\tSSID: Cafe
\tDS Parameter set: channel 6
BSS aa:bb:cc:00:00:04(on wlan1)
\tfreq: 2412
\tcapability: ESS Privacy (0x0411)
\tsignal: -85.00 dBm
\tSSID: Far
\tDS Parameter set: channel 1
\tWPA:\t * Version: 1
"""

SURVEY_DUMP = """\
Survey data from wlan1
\tfrequency:\t\t\t2412 MHz
\tnoise:\t\t\t\t-95 dBm
\tchannel active time:\t\t100 ms
\tchannel busy time:\t\t10 ms
Survey data from wlan1
\tfrequency:\t\t\t2437 MHz
\tnoise:\t\t\t\t-92 dBm
\tchannel active time:\t\t100 ms
\tchannel busy time:\t\t60 ms
Survey data from wlan1
\tfrequency:\t\t\t5180 MHz [in use]
\tnoise:\t\t\t\t-90 dBm
\tchannel active time:\t\t200 ms
\tchannel busy time:\t\t50 ms
"""


def test_parse_iw_scan_and_survey() -> None:
    from pimon.helper.wifisurvey import merge_passes, parse_iw_scan, parse_survey_dump

    nets = parse_iw_scan(IW_SCAN)
    home = nets[0]
    assert home["bssid"] == "aa:bb:cc:00:00:01" and home["in_use"]
    assert (home["channel"], home["width_mhz"], home["center_freq"]) == (36, 80, 5210)
    assert home["security"] == "WPA2 WPA3" and home["stations"] == 4
    assert home["utilisation_pct"] == 20 and home["signal"] == 100
    assert [n["security"] for n in nets[1:]] == ["WPA2", "", "WPA1"]
    assert nets[1]["channel"] == 6 and nets[1]["width_mhz"] == 20
    sv = parse_survey_dump(SURVEY_DUMP)
    assert (
        sv[2437]["busy_pct"] == 60
        and sv[5180]["in_use"]
        and sv[2412]["noise_dbm"] == -95
    )
    # A network missed by one scan but seen by another is kept, strongest reading.
    weaker = [{**nets[1], "signal_dbm": -70.0}]
    merged = merge_passes([nets[:1], weaker, nets[1:2]])
    assert [n["bssid"] for n in merged] == ["aa:bb:cc:00:00:01", "aa:bb:cc:00:00:02"]
    assert merged[1]["signal_dbm"] == -61.0 and merged[1]["seen"] == 2


def test_survey_recommends_busiest_for_monitor_quietest_for_ap(
    node: tuple[Helper, FakeNode, Path],
) -> None:
    helper, fake, _etc = node
    orig = fake.__call__

    def runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        if cmd[:2] == ["iw", "dev"] and cmd[3:] == ["scan"]:
            fake.calls.append(cmd)
            # The first scan misses the far network; later ones catch it.
            n = sum(1 for c in fake.calls if c[3:] == ["scan"])
            text = IW_SCAN if n > 1 else IW_SCAN.split("BSS aa:bb:cc:00:00:04")[0]
            return subprocess.CompletedProcess(cmd, 0, text, "")
        if cmd[3:] == ["survey", "dump"]:
            return subprocess.CompletedProcess(cmd, 0, SURVEY_DUMP, "")
        return orig(cmd, timeout)

    helper.wifi._run_cmd = runner  # type: ignore[union-attr]
    res = _ok(helper.handle({"op": "wifi_survey", "radio": RID, "passes": 3}))
    assert res["found_per_pass"] == [3, 4, 4] and len(res["networks"]) == 4
    rec = res["recommend"]
    # Monitor: channel 6 has the most networks (2).
    assert rec["monitor"]["channel"] == 6 and rec["monitor"]["width"] == "20"
    # AP: Home (-48 dBm, 80 MHz) covers 36-48, but 36 also shares its primary
    # channel and is 25% busy, so 40 wins on 5 GHz. On 2.4 GHz (this radio
    # has 1, 6 and 13) channel 1 with one faint network beats busy 6, but is
    # not quiet enough to prefer 2.4 GHz over 5.
    by = {(c["band"], c["channel"]): c for c in res["channels"]}
    assert by[("5", 36)]["networks"] == 1 and by[("2.4", 6)]["busy_pct"] == 60
    assert not by[("5", 52)]["ap_ok"] and by[("5", 52)]["ap_score"] is None
    assert (rec["ap"]["band"], rec["ap"]["channel"]) == ("5", 40)
    assert [(a["band"], a["channel"]) for a in rec["ap"]["alternatives"]] == [
        ("2.4", 1)
    ]
    assert (
        helper.handle({"op": "wifi_survey", "radio": RID, "passes": 9})["code"]
        == "invalid"
    )


def test_ap_pick_avoids_overlap() -> None:
    from pimon.helper.wifisurvey import analyse

    chans = [
        {"channel": c, "freq": 2407 + 5 * c, "band": "2.4", "disabled": False,
         "no_ir": False, "radar": False}
        for c in range(1, 14)
    ]  # fmt: skip
    loud = {"band": "2.4", "width_mhz": 20, "signal_dbm": -40.0}
    nets = [
        {**loud, "channel": 1, "center_freq": 2412},
        {**loud, "channel": 4, "center_freq": 2427},  # bleeds into 1 and 6
        {**loud, "channel": 11, "center_freq": 2462, "signal_dbm": -85.0},
    ]
    res = analyse(chans, nets, {})
    rows = {r["channel"]: r for r in res["channels"]}
    assert rows[6]["overlapping"] == 1 and rows[1]["overlapping"] == 2
    # Only 1/6/11 are candidates; 11 has just one faint neighbour.
    assert res["recommend"]["ap"]["channel"] == 11
    assert res["recommend"]["monitor"]["channel"] in (1, 4)


# ---------------------------------------------------------- active probe


def test_wifi_probe_identifies_device(
    node: tuple[Helper, FakeNode, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    helper, fake, _etc = node
    orig = fake.__call__

    def runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        if cmd[:4] == ["nmcli", "device", "wifi", "connect"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["nmcli", "-g", "IP4.GATEWAY,IP4.ADDRESS"]:
            return subprocess.CompletedProcess(
                cmd, 0, "192.168.4.1\n192.168.4.22/24\n", ""
            )
        return orig(cmd, timeout)

    helper.wifi._run_cmd = runner  # type: ignore[union-attr]
    monkeypatch.setattr(
        helper.wifi,
        "_http_banner",
        lambda ip: {
            "url": f"http://{ip}/",
            "status": 200,
            "server": "lighttpd",
            "title": "Ring",
        },
    )
    monkeypatch.setattr(
        helper.wifi,
        "_ssdp_locations",
        lambda iface, timeout=3.0: ["http://192.168.4.1:8080/desc.xml"],
    )
    monkeypatch.setattr(
        helper.wifi,
        "_fetch_url",
        lambda url: (
            b"<root xmlns='urn:schemas-upnp-org:device-1-0'><device>"
            b"<friendlyName>Ring Video Doorbell</friendlyName>"
            b"<manufacturer>Ring</manufacturer><modelName>8VR1S7</modelName>"
            b"</device></root>"
        ),
    )
    monkeypatch.setattr(helper.wifi, "_avahi_browse", lambda iface: None)

    res = _ok(
        helper.handle(
            {
                "op": "wifi_probe",
                "radio": RID,
                "ssid": "Ring Setup fc",
                "bssid": "f0:45:da:f0:d7:fd",
            }
        )
    )
    assert res["connected"] and res["gateway"] == "192.168.4.1"
    f = res["findings"]
    assert f["http"]["server"] == "lighttpd"
    assert f["upnp"][0]["model_name"] == "8VR1S7"
    assert f["upnp"][0]["manufacturer"] == "Ring"
    # The temporary connection is torn down afterwards.
    assert ["nmcli", "connection", "delete", "pimon-probe-b12345"] in fake.calls


def test_wifi_probe_refuses_secured_network(
    node: tuple[Helper, FakeNode, Path],
) -> None:
    helper, fake, _etc = node
    orig = fake.__call__

    def runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        if cmd[:4] == ["nmcli", "device", "wifi", "connect"]:
            return subprocess.CompletedProcess(
                cmd, 4, "", "Error: 802-11-wireless-security.psk: property is missing"
            )
        return orig(cmd, timeout)

    helper.wifi._run_cmd = runner  # type: ignore[union-attr]
    resp = helper.handle({"op": "wifi_probe", "radio": RID, "ssid": "SecuredNet"})
    assert resp["code"] == "invalid" and "open" in resp["message"]
