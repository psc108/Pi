"""Router (USP/TR-369) controller: credential store (offline) and USP
operations against a fake hub client."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pimon.helper.config import RouterConfig
from pimon.helper.protocol import HelperError
from pimon.helper.router import DHCP_RESV, FW_RULE_TABLE, RouterController


@pytest.fixture
def rc(tmp_path: Path) -> RouterController:
    cfg = RouterConfig(state_dir=tmp_path / "router", usp_timeout_s=1.0)
    return RouterController(cfg)


def _seed(
    ctl: RouterController,
    blocked: set[str] | None = None,
    reservations: dict[str, str] | None = None,
    pauses: dict[str, int] | None = None,
    schedules: list[dict[str, Any]] | None = None,
) -> None:
    ctl._write_state(
        {
            "blocked": set(blocked or set()),
            "reservations": reservations or {},
            "pauses": pauses or {},
            "schedules": schedules or [],
        }
    )


_GOOD = {
    "host": "192.168.1.254",
    "port": 443,
    "ws_path": "/ws",
    "user": "admin",
    "scope": "admin",
    "serial": ":119746:2632003198",
    "agent_id": "",
    "password": "s3cret-admin",
}


# --------------------------------------------------------------- config store
def test_config_set_stores_password_0600_and_never_returns_it(
    rc: RouterController,
) -> None:
    out = rc.config_set(dict(_GOOD))
    assert out["configured"] is True and out["has_password"] is True
    assert "password" not in out  # never handed back
    assert out["host"] == "192.168.1.254"
    # agent_id derived from the serial when left blank.
    assert out["agent_id"] == "os::012345-:119746:2632003198"
    path = rc.cfg.state_dir / "router.json"
    assert path.stat().st_mode & 0o777 == 0o600
    stored = json.loads(path.read_text())
    assert stored["password"] == "s3cret-admin"  # at rest, root-only


def test_config_update_keeps_password_when_omitted(rc: RouterController) -> None:
    rc.config_set(dict(_GOOD))
    # Re-save without a password (e.g. changing only the host).
    fields = dict(_GOOD)
    fields["password"] = ""
    fields["host"] = "10.0.0.1"
    out = rc.config_set(fields)
    assert out["host"] == "10.0.0.1" and out["has_password"] is True
    stored = json.loads((rc.cfg.state_dir / "router.json").read_text())
    assert stored["password"] == "s3cret-admin"


def test_config_set_validates(rc: RouterController) -> None:
    for bad in (
        {**_GOOD, "port": 0},
        {**_GOOD, "serial": ""},
        {**_GOOD, "scope": "root"},
        {**_GOOD, "ws_path": "ws"},
    ):
        with pytest.raises(HelperError):
            rc.config_set(bad)


def test_config_accepts_plus_separated_serial(rc: RouterController) -> None:
    # BT/EE hubs show the serial with '+' separators.
    out = rc.config_set({**_GOOD, "serial": "+119746+2632003198", "agent_id": ""})
    assert out["serial"] == "+119746+2632003198"
    assert out["agent_id"] == "os::012345-+119746+2632003198"
    assert out["configured"] is True


def test_config_clear(rc: RouterController) -> None:
    rc.config_set(dict(_GOOD))
    out = rc.config_clear()
    assert out["configured"] is False and out["has_password"] is False
    assert not (rc.cfg.state_dir / "router.json").exists()


def test_status_not_configured_does_not_connect(rc: RouterController) -> None:
    st = rc.status()
    assert st == {"configured": False, "reachable": False}


def test_status_reports_missing_deps_cleanly(
    rc: RouterController, monkeypatch: pytest.MonkeyPatch
) -> None:
    # When paho/protobuf aren't installed, status() must degrade to an inline
    # "unreachable" with the reason, never raise an internal error.
    rc.config_set(dict(_GOOD))

    def _boom():
        raise HelperError("failed", "router support is not installed on this node")

    monkeypatch.setattr(rc, "_usp", _boom)
    st = rc.status()
    assert st["configured"] is True and st["reachable"] is False
    assert "not installed" in st["error"]


# --------------------------------------------------------------- USP ops (fake)
class FakeUsp:
    """Stand-in for usp.client.UspClient. Returns canned flat Get results and
    records every control call."""

    flat: dict[str, str] = {}
    add_path = "Device.NAT.PortMapping.3."
    calls: list[tuple] = []

    def __init__(self, transport: Any) -> None:
        self.transport = transport

    def connect(self) -> None:
        FakeUsp.calls.append(("connect", self.transport.hub_host))

    def close(self) -> None:
        pass

    def get(self, paths: list[str], max_depth: int = 0) -> dict[str, str]:
        return dict(FakeUsp.flat)

    def set(self, obj_path: str, params: dict[str, str]) -> None:
        FakeUsp.calls.append(("set", obj_path, params))

    def add(self, obj_path: str, params: dict[str, str]) -> str:
        FakeUsp.calls.append(("add", obj_path, params))
        return FakeUsp.add_path

    def delete(self, obj_paths: list[str]) -> None:
        FakeUsp.calls.append(("delete", tuple(obj_paths)))

    def operate(self, command: str, input_args=None, send_resp: bool = True) -> dict:
        FakeUsp.calls.append(("operate", command, send_resp))
        return {}


@pytest.fixture
def connected(
    rc: RouterController, monkeypatch: pytest.MonkeyPatch
) -> RouterController:
    rc.config_set(dict(_GOOD))
    FakeUsp.flat = {}
    FakeUsp.calls = []
    monkeypatch.setattr("pimon.helper.usp.client.UspClient", FakeUsp)
    return rc


def test_status_reachable_reports_device_info(connected: RouterController) -> None:
    FakeUsp.flat = {
        "Device.DeviceInfo.ModelName": "Smart Hub 2",
        "Device.DeviceInfo.SoftwareVersion": "1.2.3",
        "Device.DeviceInfo.SerialNumber": "ABC123",
        "Device.DeviceInfo.UpTime": "4242",
    }
    st = connected.status()
    assert st["configured"] and st["reachable"]
    assert st["model"] == "Smart Hub 2" and st["uptime_s"] == 4242
    assert ("connect", "192.168.1.254") in FakeUsp.calls


def test_clients_parses_hosts(connected: RouterController) -> None:
    FakeUsp.flat = {
        "Device.Hosts.Host.1.HostName": "phone",
        "Device.Hosts.Host.1.PhysAddress": "aa:bb:cc:dd:ee:ff",
        "Device.Hosts.Host.1.IPAddress": "192.168.1.20",
        "Device.Hosts.Host.1.Active": "1",
        "Device.Hosts.Host.2.HostName": "laptop",
        "Device.Hosts.Host.2.PhysAddress": "11:22:33:44:55:66",
        "Device.Hosts.Host.2.Active": "0",
    }
    out = connected.clients()
    assert out["count"] == 2
    first = out["clients"][0]  # active sorts first
    assert first["hostname"] == "phone" and first["mac"] == "AA:BB:CC:DD:EE:FF"
    assert first["active"] is True


def test_wifi_parses_radios_and_ssids(connected: RouterController) -> None:
    FakeUsp.flat = {
        "Device.WiFi.Radio.1.Enable": "1",
        "Device.WiFi.Radio.1.OperatingFrequencyBand": "2.4GHz",
        "Device.WiFi.SSID.1.SSID": "EE-QGX326",
        "Device.WiFi.SSID.1.Enable": "1",
        "Device.WiFi.SSID.1.LowerLayers": "Device.WiFi.Radio.1.",
    }
    out = connected.wifi()
    assert out["radios"][0]["enabled"] is True
    assert out["ssids"][0]["ssid"] == "EE-QGX326"
    # SSID labelled with its radio's band via LowerLayers.
    assert out["ssids"][0]["band"] == "2.4GHz"


def test_set_ssid_enabled_issues_set(connected: RouterController) -> None:
    connected.set_ssid_enabled(2, False)
    assert ("set", "Device.WiFi.SSID.2.", {"Enable": "0"}) in FakeUsp.calls


def test_reboot_is_fire_and_forget(connected: RouterController) -> None:
    out = connected.reboot()
    assert out["rebooting"] is True
    assert ("operate", "Device.Reboot()", False) in FakeUsp.calls


def test_port_forward_add_validates_and_adds(connected: RouterController) -> None:
    with pytest.raises(HelperError):
        connected.port_forward_add(80, "not-an-ip", 8080)
    out = connected.port_forward_add(443, "192.168.1.50", 8443, "TCP", "web")
    assert out["path"] == FakeUsp.add_path
    kind, path, params = next(c for c in FakeUsp.calls if c[0] == "add")
    assert (
        path == "Device.NAT.PortMapping." and params["InternalClient"] == "192.168.1.50"
    )


def test_set_wifi_passphrase_rejects_short(connected: RouterController) -> None:
    with pytest.raises(HelperError):
        connected.set_wifi_passphrase(1, "short")


def test_set_wifi_passphrase_resolves_accesspoint(connected: RouterController) -> None:
    # SSID index 3 is served by AccessPoint 5 (indices need not match).
    FakeUsp.flat = {
        "Device.WiFi.AccessPoint.5.SSIDReference": "Device.WiFi.SSID.3.",
        "Device.WiFi.AccessPoint.9.SSIDReference": "Device.WiFi.SSID.7.",
    }
    connected.set_wifi_passphrase(3, "goodpassphrase")
    sets = [c for c in FakeUsp.calls if c[0] == "set"]
    assert sets == [
        (
            "set",
            "Device.WiFi.AccessPoint.5.Security.",
            {"KeyPassphrase": "goodpassphrase"},
        )
    ]


def test_set_wifi_passphrase_unknown_ssid_errors(connected: RouterController) -> None:
    FakeUsp.flat = {"Device.WiFi.AccessPoint.5.SSIDReference": "Device.WiFi.SSID.3."}
    with pytest.raises(HelperError):
        connected.set_wifi_passphrase(99, "goodpassphrase")


# --------------------------------------------------------------- firewall
_FW_FLAT = {
    "Device.Firewall.X_BT-COM_DoS.Synflood.Enable": "1",
    "Device.Firewall.X_BT-COM_PortClamping.Enable": "0",
    "Device.IP.Interface.1.Name": "lan",
    "Device.IP.Interface.2.Name": "wan",
    # a system rule (hub default)
    "Device.Firewall.Chain.1.Rule.1.Order": "1",
    "Device.Firewall.Chain.1.Rule.1.Enable": "1",
    "Device.Firewall.Chain.1.Rule.1.Target": "Drop",
    "Device.Firewall.Chain.1.Rule.1.Description": "Default deny",
    "Device.Firewall.Chain.1.Rule.1.SourceInterface": "Device.IP.Interface.2",
    # a pimon-managed custom rule
    "Device.Firewall.Chain.1.Rule.2.Order": "2",
    "Device.Firewall.Chain.1.Rule.2.Enable": "1",
    "Device.Firewall.Chain.1.Rule.2.Target": "Accept",
    "Device.Firewall.Chain.1.Rule.2.Description": "pimon: allow NAS",
    # a legacy HouseSentinel block rule (still recognised as managed)
    "Device.Firewall.Chain.1.Rule.3.Order": "3",
    "Device.Firewall.Chain.1.Rule.3.Enable": "1",
    "Device.Firewall.Chain.1.Rule.3.Target": "Drop",
    "Device.Firewall.Chain.1.Rule.3.Description": "HS-block:AA:BB:CC:DD:EE:FF",
}


def test_firewall_parses_chains_rules_and_kinds(connected: RouterController) -> None:
    FakeUsp.flat = dict(_FW_FLAT)
    fw = connected.firewall()
    assert fw["security"] == {"synflood": True, "portclamping": False}
    rules = {r["idx"]: r for r in fw["chains"][0]["rules"]}
    assert rules[1]["kind"] == "system"
    assert rules[2]["kind"] == "custom"
    assert rules[3]["kind"] == "access"
    # interface names resolved for display.
    assert rules[1]["src_iface_name"] == "wan"


def test_firewall_add_rule_tags_custom(connected: RouterController) -> None:
    FakeUsp.flat = {}
    connected.firewall_add_rule(1, {"Target": "Accept", "Description": "allow cam"})
    add = next(c for c in FakeUsp.calls if c[0] == "add")
    assert add[1] == "Device.Firewall.Chain.1.Rule."
    assert add[2]["Description"] == "pimon: allow cam"
    assert add[2]["Target"] == "Accept"


def test_firewall_add_rule_rejects_bad_target(connected: RouterController) -> None:
    with pytest.raises(HelperError):
        connected.firewall_add_rule(1, {"Target": "Nonsense"})


def test_firewall_set_and_delete_rule(connected: RouterController) -> None:
    FakeUsp.flat = {}
    connected.firewall_set_rule(1, 2, {"Enable": "0"})
    connected.firewall_delete_rule(1, 2)
    assert ("set", "Device.Firewall.Chain.1.Rule.2.", {"Enable": "0"}) in FakeUsp.calls
    assert ("delete", ("Device.Firewall.Chain.1.Rule.2.",)) in FakeUsp.calls


def test_set_firewall_security(connected: RouterController) -> None:
    connected.set_firewall_security(synflood=False, portclamping=True)
    sets = {c[1]: c[2] for c in FakeUsp.calls if c[0] == "set"}
    assert sets["Device.Firewall.X_BT-COM_DoS.Synflood."] == {"Enable": "0"}
    assert sets["Device.Firewall.X_BT-COM_PortClamping."] == {"Enable": "1"}


# --------------------------------------------------------------- backups
def test_backup_create_list_and_0600(connected: RouterController) -> None:
    FakeUsp.flat = {
        "Device.DeviceInfo.ModelName": "Smart Hub SH40J",
        "Device.DeviceInfo.SoftwareVersion": "r5.16.3",
        "Device.WiFi.AccessPoint.1.Security.KeyPassphrase": "topsecret",
    }
    meta = connected.backup_create()
    assert meta["ok"] is True and meta["model"] == "Smart Hub SH40J"
    path = connected.cfg.state_dir / "backups" / meta["file"]
    assert path.stat().st_mode & 0o777 == 0o600  # snapshot holds a passphrase
    listing = connected.backup_list()["backups"]
    assert listing[0]["file"] == meta["file"]
    assert listing[0]["firmware"] == "r5.16.3"


def test_backup_restore_firewall_plan(connected: RouterController) -> None:
    # Snapshot the current firewall state.
    FakeUsp.flat = dict(_FW_FLAT)
    snap = connected.backup_create()
    # Live now diverges: synflood off, custom rule gone, a system rule disabled.
    live = dict(_FW_FLAT)
    live["Device.Firewall.X_BT-COM_DoS.Synflood.Enable"] = "0"
    live["Device.Firewall.Chain.1.Rule.1.Enable"] = "0"
    for k in list(live):
        if k.startswith("Device.Firewall.Chain.1.Rule.2."):
            del live[k]
    FakeUsp.flat = live
    FakeUsp.calls = []
    plan = connected.backup_restore_firewall(snap["file"], apply=False)
    assert plan["applied"] is False
    kinds = sorted(step["kind"] for step in plan["plan"])
    # security toggle back on, system rule Enable restored, managed rule re-added
    assert kinds == ["add", "security", "set_enable"]
    # dry run touched nothing.
    assert not [c for c in FakeUsp.calls if c[0] in ("set", "add", "delete")]


def test_backup_restore_firewall_apply(connected: RouterController) -> None:
    FakeUsp.flat = dict(_FW_FLAT)
    snap = connected.backup_create()
    live = dict(_FW_FLAT)
    live["Device.Firewall.X_BT-COM_DoS.Synflood.Enable"] = "0"
    FakeUsp.flat = live
    FakeUsp.calls = []
    out = connected.backup_restore_firewall(snap["file"], apply=True)
    assert out["applied"] is True
    assert (
        "set",
        "Device.Firewall.X_BT-COM_DoS.Synflood.",
        {"Enable": "1"},
    ) in FakeUsp.calls


def test_backup_restore_rejects_bad_filename(connected: RouterController) -> None:
    with pytest.raises(HelperError):
        connected.backup_restore_firewall("../etc/passwd", apply=False)


# --------------------------------------------------------------- blocking
_IFACES = {
    "Device.IP.Interface.1.Name": "lan",
    "Device.IP.Interface.2.Name": "wan",
}


def test_block_client_adds_drop_rules_and_pins_reservation(
    connected: RouterController,
) -> None:
    FakeUsp.flat = {
        **_IFACES,
        "Device.Hosts.Host.1.PhysAddress": "AA:BB:CC:DD:EE:FF",
        "Device.Hosts.Host.1.IPAddress": "192.168.1.50",
        "Device.Hosts.Host.1.IPv6Address.1.IPAddress": "2001:db8::5",
        "Device.Hosts.Host.1.IPv6Address.2.IPAddress": "fe80::5",  # link-local: skipped
    }
    out = connected.block_client("aa:bb:cc:dd:ee:ff")
    assert out["blocked"] == 1 and out["added"] == 2  # v4 + one global v6
    rule_adds = [c for c in FakeUsp.calls if c[0] == "add" and c[1] == FW_RULE_TABLE]
    assert {c[2]["SourceIP"] for c in rule_adds} == {"192.168.1.50", "2001:db8::5"}
    assert all(c[2]["Target"] == "Drop" for c in rule_adds)
    assert all(
        c[2]["Description"] == "pimon-block:AA:BB:CC:DD:EE:FF" for c in rule_adds
    )
    # IPv4 pinned via a DHCP reservation so the block holds across renewals.
    resv = [c for c in FakeUsp.calls if c[0] == "add" and c[1] == DHCP_RESV]
    assert resv and resv[0][2]["Chaddr"] == "AA:BB:CC:DD:EE:FF"
    assert resv[0][2]["Yiaddr"] == "192.168.1.50"
    # Block store is 0600 and records the MAC.
    path = connected.cfg.state_dir / "blocks.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert "AA:BB:CC:DD:EE:FF" in json.loads(path.read_text())["blocked"]


def test_block_rejects_bad_mac(connected: RouterController) -> None:
    with pytest.raises(HelperError):
        connected.block_client("not-a-mac")


def test_unblock_removes_rules_and_reservation(connected: RouterController) -> None:
    _seed(connected, {"AA:BB:CC:DD:EE:FF"}, {"AA:BB:CC:DD:EE:FF": "192.168.1.50"})
    FakeUsp.flat = {
        **_IFACES,  # device now idle / absent from Hosts
        "Device.Firewall.Chain.1.Rule.7.Description": "pimon-block:AA:BB:CC:DD:EE:FF",
        "Device.Firewall.Chain.1.Rule.7.SourceIP": "192.168.1.50",
        "Device.DHCPv4.Server.Pool.1.StaticAddress.4.Chaddr": "AA:BB:CC:DD:EE:FF",
        "Device.DHCPv4.Server.Pool.1.StaticAddress.4.Yiaddr": "192.168.1.50",
    }
    FakeUsp.calls = []
    out = connected.unblock_client("aa:bb:cc:dd:ee:ff")
    assert out["blocked"] == 0 and out["removed"] == 1
    assert ("delete", ("Device.Firewall.Chain.1.Rule.7.",)) in FakeUsp.calls
    assert (
        "delete",
        ("Device.DHCPv4.Server.Pool.1.StaticAddress.4.",),
    ) in FakeUsp.calls
    stored = json.loads((connected.cfg.state_dir / "blocks.json").read_text())
    assert "AA:BB:CC:DD:EE:FF" not in stored["blocked"]
    assert stored["reservations"] == {}


def test_block_does_not_duplicate_existing_rule(connected: RouterController) -> None:
    _seed(connected, {"AA:BB:CC:DD:EE:FF"})
    FakeUsp.flat = {
        **_IFACES,
        "Device.Hosts.Host.1.PhysAddress": "AA:BB:CC:DD:EE:FF",
        "Device.Hosts.Host.1.IPAddress": "192.168.1.50",
        # the Drop rule for that address is already present
        "Device.Firewall.Chain.1.Rule.7.Description": "pimon-block:AA:BB:CC:DD:EE:FF",
        "Device.Firewall.Chain.1.Rule.7.SourceIP": "192.168.1.50",
    }
    FakeUsp.calls = []
    out = connected.reconcile()
    assert out["added"] == 0 and out["removed"] == 0
    assert not [c for c in FakeUsp.calls if c[0] == "add" and c[1] == FW_RULE_TABLE]


def test_reconcile_reports_unresolved(connected: RouterController) -> None:
    _seed(connected, {"AA:BB:CC:DD:EE:FF"})
    FakeUsp.flat = dict(_IFACES)  # MAC is not among the current Hosts
    out = connected.reconcile()
    assert out["added"] == 0
    assert out["unresolved"] == ["AA:BB:CC:DD:EE:FF"]


def test_reconcile_needs_lan_and_wan(connected: RouterController) -> None:
    _seed(connected, {"AA:BB:CC:DD:EE:FF"})
    FakeUsp.flat = {"Device.IP.Interface.1.Name": "lan"}  # no wan/lte
    with pytest.raises(HelperError):
        connected.reconcile()


def test_clients_marks_blocked(connected: RouterController) -> None:
    _seed(connected, {"AA:BB:CC:DD:EE:FF"})
    FakeUsp.flat = {
        "Device.Hosts.Host.1.PhysAddress": "AA:BB:CC:DD:EE:FF",
        "Device.Hosts.Host.1.Active": "1",
        "Device.Hosts.Host.2.PhysAddress": "11:22:33:44:55:66",
        "Device.Hosts.Host.2.Active": "1",
    }
    cl = connected.clients()
    by = {h["mac"]: h for h in cl["clients"]}
    assert by["AA:BB:CC:DD:EE:FF"]["blocked"] is True
    assert by["11:22:33:44:55:66"]["blocked"] is False
    assert cl["blocked_count"] == 1
    assert connected.blocks_list()["blocked"] == ["AA:BB:CC:DD:EE:FF"]


# ---------------------------------------------------- pause & schedules (4b/2)
import datetime  # noqa: E402

from pimon.helper.router import _schedule_active  # noqa: E402


def test_schedule_active_simple_window() -> None:
    mon_8pm = datetime.datetime(2026, 12, 14, 20, 0)  # Monday
    # 19:00-22:00 on Mondays (day 0)
    assert _schedule_active("0", 19 * 60, 22 * 60, mon_8pm) is True
    assert _schedule_active("0", 21 * 60, 22 * 60, mon_8pm) is False  # before window
    assert _schedule_active("1", 19 * 60, 22 * 60, mon_8pm) is False  # wrong day


def test_schedule_active_wraps_midnight() -> None:
    # 22:00-07:00 starting Monday: the Tuesday 02:00 slot belongs to Monday's window.
    tue_2am = datetime.datetime(2026, 12, 15, 2, 0)  # Tuesday
    assert _schedule_active("0", 22 * 60, 7 * 60, tue_2am) is True  # Monday's window
    mon_11pm = datetime.datetime(2026, 12, 14, 23, 0)  # Monday
    assert _schedule_active("0", 22 * 60, 7 * 60, mon_11pm) is True
    tue_8am = datetime.datetime(2026, 12, 15, 8, 0)
    assert _schedule_active("0", 22 * 60, 7 * 60, tue_8am) is False  # window closed


def test_schedule_active_everyday_when_days_blank() -> None:
    any_day = datetime.datetime(2026, 12, 17, 23, 30)  # Thursday
    assert _schedule_active("", 23 * 60, 7 * 60, any_day) is True


def test_pause_blocks_then_lifts_on_reconcile(connected: RouterController) -> None:
    FakeUsp.flat = {
        **_IFACES,
        "Device.Hosts.Host.1.PhysAddress": "AA:BB:CC:DD:EE:FF",
        "Device.Hosts.Host.1.IPAddress": "192.168.1.50",
    }
    out = connected.pause_client("aa:bb:cc:dd:ee:ff", 60)
    assert out["blocked"] == 1 and out["added"] == 1  # v4 Drop rule added
    bl = connected.blocks_list()
    assert "AA:BB:CC:DD:EE:FF" in bl["pauses"]
    assert bl["effective"] == ["AA:BB:CC:DD:EE:FF"]
    assert bl["blocked"] == []  # a pause is not a manual block
    # Make the pause already-elapsed, then reconcile: the rule is withdrawn.
    st = connected._read_state()
    st["pauses"]["AA:BB:CC:DD:EE:FF"] = 1  # epoch in the past
    connected._write_state(st)
    FakeUsp.flat["Device.Firewall.Chain.1.Rule.7.Description"] = (
        "pimon-block:AA:BB:CC:DD:EE:FF"
    )
    FakeUsp.flat["Device.Firewall.Chain.1.Rule.7.SourceIP"] = "192.168.1.50"
    out = connected.reconcile()
    assert out["blocked"] == 0 and out["removed"] == 1
    assert connected._read_state()["pauses"] == {}  # elapsed pause pruned


def test_schedule_add_delete_and_enable(connected: RouterController) -> None:
    FakeUsp.flat = dict(_IFACES)
    connected.schedule_add("aa:bb:cc:dd:ee:ff", "0,1,2", "22:00", "07:00", "night")
    scheds = connected.blocks_list()["schedules"]
    assert len(scheds) == 1
    s = scheds[0]
    assert s["mac"] == "AA:BB:CC:DD:EE:FF" and s["days"] == "0,1,2"
    assert s["start_min"] == 22 * 60 and s["end_min"] == 7 * 60
    assert s["enabled"] is True and s["label"] == "night"
    sid = s["id"]
    connected.schedule_set_enabled(sid, False)
    assert connected.blocks_list()["schedules"][0]["enabled"] is False
    connected.schedule_delete(sid)
    assert connected.blocks_list()["schedules"] == []


def test_active_schedule_blocks_via_effective(connected: RouterController) -> None:
    FakeUsp.flat = {
        **_IFACES,
        "Device.Hosts.Host.1.PhysAddress": "AA:BB:CC:DD:EE:FF",
        "Device.Hosts.Host.1.IPAddress": "192.168.1.50",
    }
    now = datetime.datetime.now()
    # a window spanning right now, every day
    start = (now.hour * 60 + now.minute - 5) % 1440
    end = (now.hour * 60 + now.minute + 55) % 1440
    _seed(
        connected,
        schedules=[
            {
                "id": "abc123",
                "mac": "AA:BB:CC:DD:EE:FF",
                "days": "",
                "start_min": start,
                "end_min": end,
                "enabled": True,
            }
        ],
    )
    out = connected.reconcile()
    assert out["blocked"] == 1 and out["added"] == 1
    # clients() reports the schedule reason, but not as a manual block
    cl = connected.clients()
    h = next(c for c in cl["clients"] if c["mac"] == "AA:BB:CC:DD:EE:FF")
    assert h["block_reason"] == "schedule" and h["blocked"] is False
    assert cl["reconcile_due"] is True
