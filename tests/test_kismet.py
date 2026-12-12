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

    def inventory(self) -> list[dict[str, Any]]:
        return [{"id": RID, "primary": "wlan1", "mac": "00:c0:ca:b1:23:45",
                 "phy": "phy1", "allowed": [["monitor"]]}]  # fmt: skip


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
    # Don't sleep or open real sockets; default to "web port is up".
    c._sleep = lambda _d: None
    c._probe = lambda _h, _p: True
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
        "logs": [], "capture": None, "can_install": False, "install": None,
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
    # The Wi-Fi card's claim view reports whatever Kismet (or a capture) holds.
    assert helper.wifi.capture_claim() is None
    # With a claim written and the unit "active", apply on that radio is refused.
    helper.kismet._write_claim({"radio": RID})
    helper.kismet._active = lambda _u: True  # type: ignore[method-assign]
    assert helper.wifi.capture_claim() == RID
    resp = helper.handle({"op": "wifi_apply", "radio": RID, "roles": {}})
    assert resp["code"] == "conflict" and "Kismet" in resp["message"]


def test_install_refuses_bad_arch(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, fake, _etc = ctl
    c._which = lambda _n: None  # not installed yet

    def runner(cmd, timeout):
        if cmd[:1] == ["dpkg"]:
            return subprocess.CompletedProcess(cmd, 0, "armhf\n", "")
        return fake(cmd, timeout)

    c._run = runner
    with pytest.raises(HelperError) as e:
        c.install()
    assert e.value.code == "failed" and "armhf" in e.value.message


def test_install_launches_job_and_status_tracks_it(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path], tmp_path: Path
) -> None:
    c, _wifi, fake, _etc = ctl
    c._which = lambda _n: None
    (tmp_path / "os-release").write_text('VERSION_CODENAME="trixie"\n')
    import pimon.helper.kismet as kmod

    def runner(cmd, timeout):
        if cmd[:1] == ["dpkg"]:
            return subprocess.CompletedProcess(cmd, 0, "arm64\n", "")
        return fake(cmd, timeout)

    c._run = runner
    monkey = kmod.OS_RELEASE
    kmod.OS_RELEASE = tmp_path / "os-release"
    try:
        st = c.install()
    finally:
        kmod.OS_RELEASE = monkey
    assert st["status"] == "running" and st["codename"] == "trixie"
    launch = next(x for x in fake.calls if x and x[0] == "systemd-run")
    assert f"--unit={kmod.INSTALL_UNIT}" in launch and "install-job" in launch
    fake.active = True  # the install unit is now running
    full = c.status()
    assert full["can_install"] and full["install"]["running"]
    # Already installed: refuse a second install.
    c._which = lambda n: "/usr/bin/kismet"
    with pytest.raises(HelperError) as e:
        c.install()
    assert e.value.code == "conflict"


def test_run_install_job_adds_repo_and_reports(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pimon.helper.kismet as kmod

    c, _wifi, _fake, _etc = ctl
    keyring = tmp_path / "keyring.gpg"
    sources = tmp_path / "kismet.list"
    monkeypatch.setattr(kmod, "KEYRING", keyring)
    monkeypatch.setattr(kmod, "SOURCES_LIST", sources)
    c._install_file.parent.mkdir(parents=True, exist_ok=True)
    c._install_file.write_text('{"status": "running", "codename": "trixie"}')

    calls: list[list[str]] = []

    # curl returns key bytes; gpg writes the keyring; apt etc. succeed.
    def run(cmd, **kw):
        calls.append(list(cmd))
        if cmd[0] == "curl":
            return subprocess.CompletedProcess(cmd, 0, b"KEYDATA", b"")
        if cmd[0] == "gpg":
            keyring.write_bytes(b"gpgkeyring")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(kmod.subprocess, "run", run)
    rc = c.run_install_job()
    assert rc == 0
    job = c._install_status()
    assert job["status"] == "success" and job["step"] == "done"
    assert (
        "signed-by=" in sources.read_text()
        and "trixie trixie main" in sources.read_text()
    )
    assert ["apt-get", "install", "-y", "--no-install-recommends", "kismet"] in calls


def test_run_install_job_fails_without_key(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pimon.helper.kismet as kmod

    c, _wifi, _fake, _etc = ctl
    c._install_file.parent.mkdir(parents=True, exist_ok=True)
    c._install_file.write_text('{"status": "running", "codename": "trixie"}')
    monkeypatch.setattr(
        kmod.subprocess, "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, b"", b"404"),
    )  # fmt: skip
    assert c.run_install_job() == 1
    assert c._install_status()["status"] == "failed"


def test_runs_as_root_by_default_no_user_property(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, fake, _etc = ctl  # fixture sets user=None
    c.start({"radio": RID, "mode": "hop"})
    launch = next(x for x in fake.calls if x and x[0] == "systemd-run")
    assert not any(a.startswith("--property=User=") for a in launch)


def test_missing_configured_user_is_a_clear_error_not_a_crash(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, wifi, _fake, _etc = ctl
    c.cfg.user = "ghost-user-that-does-not-exist"
    with pytest.raises(HelperError) as e:
        c.start({"radio": RID, "mode": "hop"})
    assert e.value.code == "failed" and "does not exist" in e.value.message
    # The adapter is never claimed when the user is invalid (checked first).
    assert wifi.claimed == []


def test_configured_user_that_exists_is_used(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    import getpass

    c, _wifi, fake, _etc = ctl
    c.cfg.user = getpass.getuser()  # the test runner's own user certainly exists
    c.start({"radio": RID, "mode": "hop"})
    launch = next(x for x in fake.calls if x and x[0] == "systemd-run")
    assert f"--property=User={c.cfg.user}" in launch


def test_start_surfaces_log_when_kismet_exits_immediately(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, wifi, _fake, _etc = ctl
    # The unit is gone by the time we poll: Kismet crashed on launch.
    c._active = lambda _unit: False
    with pytest.raises(HelperError) as e:
        c.start({"radio": RID, "mode": "hop"})
    assert e.value.code == "failed"
    assert "exited right away" in e.value.message
    assert "Could not open interface" in (e.value.detail or {}).get("output", "")
    # The adapter was handed back, and no claim was left behind.
    assert wifi.released == [RID]
    assert not c.claim_file.exists()


def test_start_notes_when_web_port_is_slow(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, _fake, _etc = ctl
    c._probe = lambda _h, _p: False  # unit stays active but port never answers
    st = c.start({"radio": RID, "mode": "hop"})
    assert st["running"] is True
    assert any("has not answered yet" in n for n in st.get("notes", []))
    assert c.claim_file.exists()


def test_launch_uses_homedir_not_confdir(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    # --confdir would move Kismet's whole config dir (2026-10-R1+) and break
    # the shipped kismet.conf's include of kismet_httpd.conf; --homedir only
    # relocates the generated web login.
    c, _wifi, fake, _etc = ctl
    c.start({"radio": RID, "mode": "hop"})
    launch = next(x for x in fake.calls if x and x[0] == "systemd-run")
    assert "--confdir" not in launch
    assert "--homedir" in launch
    assert launch[launch.index("--homedir") + 1] == str(c.cfg.state_dir)


def _write_creds(c: KismetController) -> None:
    d = c.cfg.state_dir / ".kismet"
    d.mkdir(parents=True, exist_ok=True)
    (d / "kismet_httpd.conf").write_text(
        "httpd_username=admin\nhttpd_password=secret\n"
    )


def test_live_graph_needs_kismet_running(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, _fake, _etc = ctl
    with pytest.raises(HelperError) as e:
        c.live_graph()
    assert e.value.code == "conflict"


def test_live_graph_builds_from_kismet_devices(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, fake, _etc = ctl
    fake.active = True
    _write_creds(c)
    devices = [
        {
            "mac": "AA:BB:CC:00:00:01",
            "type": "Wi-Fi AP",
            "name": "Home",
            "packets": 120,
            "signal": -42,
            "bssid": "",
            "probes": {},
            "geo": [0, 0],
        },
        {
            "mac": "11:22:33:44:55:66",
            "type": "Wi-Fi Client",
            "name": "",
            "packets": 30,
            "signal": -55,
            "bssid": "AA:BB:CC:00:00:01",
            "probes": {"0": {"dot11.probedssid.ssid": "Cafe"}},
            "geo": [0, 0],
        },
        {"mac": "99:99:99:99:99:99", "type": "BTLE", "name": "", "packets": 5},
    ]
    calls: list[tuple[str, bytes | None, dict[str, str]]] = []

    def fetch(url: str, data: bytes | None, headers: dict[str, str]):
        calls.append((url, data, headers))
        if url.endswith("/devices/views/all/devices.json"):
            return 200, __import__("json").dumps(devices)
        return 404, ""

    c._fetch = fetch
    g = c.live_graph()
    assert g["live"] is True and g["gps"]["source"] == "kismet"
    nodes = {n["id"]: n for n in g["nodes"]}
    assert nodes["aa:bb:cc:00:00:01"]["type"] == "ap"
    assert nodes["aa:bb:cc:00:00:01"]["label"] == "Home"
    assert nodes["11:22:33:44:55:66"]["type"] == "client"
    assert "ssid:Cafe" in nodes and nodes["ssid:Cafe"]["type"] == "ssid"
    assert "99:99:99:99:99:99" not in nodes  # non-Wi-Fi skipped
    kinds = {(e["src"], e["dst"], e["kind"]) for e in g["edges"]}
    assert ("11:22:33:44:55:66", "aa:bb:cc:00:00:01", "connected") in kinds
    assert ("11:22:33:44:55:66", "ssid:Cafe", "probe") in kinds
    assert g["gps"]["available"] is False  # geo was 0,0 (no fix)
    # Device call carried HTTP Basic auth from the stored login.
    dev_call = next(c for c in calls if c[0].endswith("devices.json"))
    assert dev_call[2]["Authorization"].startswith("Basic ")


def test_live_graph_marks_gps_when_located(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, fake, _etc = ctl
    fake.active = True
    _write_creds(c)
    devices = [
        {
            "mac": "AA:BB:CC:00:00:01",
            "type": "Wi-Fi AP",
            "name": "Home",
            "packets": 5,
            "signal": -40,
            "geo": [-1.5, 52.5],
        },
    ]

    def fetch(url: str, data: bytes | None, headers: dict[str, str]):
        if url.endswith("/devices/views/all/devices.json"):
            return 200, __import__("json").dumps(devices)
        if url.endswith("/gps/location.json"):
            return 200, '{"kismet.common.location.geopoint": [-1.5, 52.5]}'
        return 404, ""

    c._fetch = fetch
    g = c.live_graph()
    ap = g["nodes"][0]
    assert ap["lat"] == 52.5 and ap["lon"] == -1.5
    assert g["gps"]["available"] is True
    assert g["gps"]["center"] == {"lat": 52.5, "lon": -1.5}


def test_live_graph_rejects_bad_login(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, fake, _etc = ctl
    fake.active = True
    _write_creds(c)
    c._fetch = lambda url, data, headers: (401, "")
    with pytest.raises(HelperError) as e:
        c.live_graph()
    assert "login" in e.value.message


def test_live_graph_marks_our_radio_as_us(
    ctl: tuple[KismetController, FakeWifi, FakeSystemd, Path],
) -> None:
    c, _wifi, fake, _etc = ctl
    fake.active = True
    _write_creds(c)
    devices = [
        {
            "mac": "AA:BB:CC:00:00:01",
            "type": "Wi-Fi AP",
            "name": "Home",
            "packets": 9,
            "signal": -40,
        },
    ]

    def fetch(url: str, data: bytes | None, headers: dict[str, str]):
        if url.endswith("/devices/views/all/devices.json"):
            return 200, __import__("json").dumps(devices)
        return 404, ""

    c._fetch = fetch
    g = c.live_graph()
    us = [n for n in g["nodes"] if n["type"] == "self"]
    assert len(us) == 1 and us[0]["label"] == "Us"
    assert us[0]["id"] == "00:c0:ca:b1:23:45"
