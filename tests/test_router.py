"""Router (USP/TR-369) controller: credential store (offline) and USP
operations against a fake hub client."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pimon.helper.config import RouterConfig
from pimon.helper.protocol import HelperError
from pimon.helper.router import RouterController


@pytest.fixture
def rc(tmp_path: Path) -> RouterController:
    cfg = RouterConfig(state_dir=tmp_path / "router", usp_timeout_s=1.0)
    return RouterController(cfg)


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
