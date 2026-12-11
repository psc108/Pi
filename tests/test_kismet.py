from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from pimon.helper.config import HelperConfig, KismetConfig
from pimon.helper.kismet import UNIT, KismetController
from pimon.helper.ops import Helper
from pimon.helper.protocol import HelperError

RID = "00c0cab12345"


class FakeWifi:
    """Stands in for pimon.helper.wifi.Wifi for the capture handoff."""

    def __init__(self) -> None:
        self.claimed: list[str] = []
        self.released: list[str] = []
        self.present = True

    def claim_for_capture(self, rid: str) -> dict[str, Any]:
        if not self.present:
            raise HelperError("failed", "phy1 has no network interface")
        self.claimed.append(rid)
        return {"phy": "phy1", "interface": "wlan1", "mac": "00:c0:ca:b1:23:45"}

    def release_capture(self, rid: str) -> list[str]:
        self.released.append(rid)
        return ["client reconnected"]


class FakeSystemd:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.active = False
        self.start_rc = 0
        self.result = "success"

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        out, rc = "", 0
        if cmd[:2] == ["systemctl", "is-active"]:
            out, rc = ("active\n", 0) if self.active else ("inactive\n", 3)
        elif cmd[0] == "systemd-run":
            rc = self.start_rc
            if rc == 0:
                self.active = True
            else:
                out = "Failed to start transient service"
        elif cmd[:2] == ["systemctl", "stop"]:
            self.active = False
        elif cmd[:2] == ["systemctl", "show"]:
            out = f"Result={self.result}\nExecMainStatus=0\n"
        elif cmd[1:2] == ["--version"] and cmd[0].endswith("kismet"):
            out = "Kismet 2024-08-R1\n"
        elif cmd[0] == "journalctl":
            out = "FATAL: Could not open interface\n"
        return subprocess.CompletedProcess(cmd, rc, out, "")


@pytest.fixture
def ctl(tmp_path: Path) -> tuple[KismetController, FakeWifi, FakeSystemd, Path]:
    etc = tmp_path / "etc"
    cfg = KismetConfig(
        config_file=etc / "kismet" / "kismet_site.conf",
        log_dir=tmp_path / "logs",
        state_dir=tmp_path / "state",
        user=None,  # run as root in tests (no chown)
    )
    fake = FakeSystemd()
    wifi = FakeWifi()
    which = {"kismet": "/usr/bin/kismet"}
    c = KismetController(
        cfg, fake, config_path=etc / "helper.yaml", wifi=wifi,
        which=lambda n: which.get(n),
    )  # fmt: skip
    return c, wifi, fake, etc


def test_status_before_install(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, _fake, _etc = ctl
    c._which = lambda _n: None
    st = c.status()
    assert st == {
        "configured": True, "installed": False, "version": None, "running": False,
        "url": "/kismet/", "bind": "127.0.0.1:2501", "log_dir": str(c.cfg.log_dir),
        "logs": [], "capture": None,
    }  # fmt: skip


def test_start_claims_adapter_writes_config_and_launches(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, wifi, fake, etc = ctl
    st = c.start({"radio": RID, "mode": "hop"})
    assert wifi.claimed == [RID]
    assert st["running"] and st["capture"]["interface"] == "wlan1"
    assert st["version"] == "2024-08-R1"
    conf = (etc / "kismet" / "kismet_site.conf").read_text()
    assert "httpd_uri_prefix=/kismet" in conf and "httpd_port=2501" in conf
    assert "source=wlan1:name=pimon-wlan1,channel_hop=true" in conf
    launch = next(c for c in fake.calls if c and c[0] == "systemd-run")
    assert f"--unit={UNIT}" in launch and launch[-1].endswith("kismet") is False
    assert "/usr/bin/kismet" in launch
    # The claim marks the radio as Kismet's.
    assert c.claimed_radio() == RID


def test_start_refuses_when_not_installed_or_running(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, wifi, fake, _etc = ctl
    c._which = lambda _n: None
    with pytest.raises(HelperError) as e:
        c.start({"radio": RID})
    assert e.value.code == "failed" and "not installed" in e.value.message
    assert wifi.claimed == []  # adapter not touched when we can't start
    c._which = lambda n: "/usr/bin/kismet"
    fake.active = True
    with pytest.raises(HelperError) as e:
        c.start({"radio": RID})
    assert e.value.code == "conflict"


def test_launch_failure_releases_the_adapter(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, wifi, fake, _etc = ctl
    fake.start_rc = 1
    with pytest.raises(HelperError) as e:
        c.start({"radio": RID, "mode": "hop"})
    assert e.value.code == "failed"
    assert wifi.claimed == [RID] and wifi.released == [RID]
    assert c.claimed_radio() is None  # no lingering claim


def test_mode_band_and_lock(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, _fake, etc = ctl
    c.start({"radio": RID, "mode": "band", "band": "5"})
    conf = (etc / "kismet" / "kismet_site.conf").read_text()
    assert "channel_hop=true" in conf and "36," in conf and "channel=" not in conf
    c.stop()
    c.start({"radio": RID, "mode": "lock", "channel": 6})
    conf = (etc / "kismet" / "kismet_site.conf").read_text()
    assert "channel=6" in conf and "channel_hop=false" in conf


def test_bad_requests(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, _fake, _etc = ctl
    for req, msg in [
        ({"radio": "nothex", "mode": "hop"}, "12-hex-digit"),
        ({"radio": RID, "mode": "sideways"}, "mode must be"),
        ({"radio": RID, "mode": "lock"}, "channel is needed"),
        ({"radio": RID, "mode": "band"}, "band must be"),
    ]:
        with pytest.raises(HelperError) as e:
            c.start(req)
        assert msg in e.value.message


def test_stop_releases_and_clears_claim(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, wifi, fake, _etc = ctl
    c.start({"radio": RID, "mode": "hop"})
    res = c.stop()
    assert res["stopped"] and wifi.released == [RID]
    assert ["systemctl", "stop", UNIT] in fake.calls
    assert c.claimed_radio() is None
    # Stopping again when already stopped still tidies a stray claim.
    c._write_claim({"radio": RID})
    res = c.stop()
    assert res["stopped"] and wifi.released == [RID, RID]


def test_status_reports_a_crash(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, fake, _etc = ctl
    fake.result = "exit-code"  # the unit died
    st = c.status()
    assert not st["running"] and "Could not open interface" in st["error"]


def test_helper_wires_kismet_and_wifi_claim(tmp_path: Path) -> None:
    """The Helper gives Kismet the Wi-Fi handle and the Wi-Fi card learns the
    claim, so it refuses a radio Kismet is capturing on."""
    cfg = HelperConfig.model_validate(
        {
            "backup_dir": str(tmp_path / "b"),
            "wifi": {
                "state_file": str(tmp_path / "wifi.json"),
                "nm_connections_dir": str(tmp_path / "nm"),
                "nm_conf_file": str(tmp_path / "nm.conf"),
                "country_file": str(tmp_path / "country.conf"),
            },
            "kismet": {
                "config_file": str(tmp_path / "kismet.conf"),
                "log_dir": str(tmp_path / "klogs"),
                "state_dir": str(tmp_path / "kstate"),
            },
        }
    )
    helper = Helper(cfg, runner=FakeSystemd(), sleep=lambda _s: None)
    assert helper.kismet is not None and helper.wifi is not None
    assert helper.wifi.capture_claim == helper.kismet.claimed_radio
    # With a claim written and the unit "active", apply on that radio is refused.
    helper.kismet._write_claim({"radio": RID})
    helper.kismet._active = lambda _u: True  # type: ignore[method-assign]
    resp = helper.handle({"op": "wifi_apply", "radio": RID, "roles": {}})
    assert resp["code"] == "conflict" and "Kismet" in resp["message"]
