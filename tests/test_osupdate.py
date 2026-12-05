# ruff: noqa: E501 - the apt fixture below is verbatim command output
from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from pimon.helper import osupdate
from pimon.helper.config import HelperConfig, OsUpdateConfig
from pimon.helper.ops import Helper
from pimon.helper.osupdate import OsUpdater, parse_apt_simulation
from pimon.helper.protocol import HelperError

SIMULATION = """\
Reading package lists...
Building dependency tree...
Calculating upgrade...
The following packages have been kept back:
  libcamera0.3 rpicam-apps
The following NEW packages will be installed:
  linux-image-6.12.25+rpt-rpi-v8
The following packages will be upgraded:
  curl libcurl4t64 raspi-firmware
3 upgraded, 1 newly installed, 1 to remove and 2 not upgraded.
Remv linux-image-6.6.51+rpt-rpi-v8 [1:6.6.51-1+rpt3]
Inst curl [8.14.1-2] (8.14.1-2+deb13u1 Debian-Security:13/stable-security [arm64])
Inst libcurl4t64 [8.14.1-2] (8.14.1-2+deb13u1 Debian-Security:13/stable-security [arm64])
Inst raspi-firmware [1:1.20250430-1] (1:1.20250915-1 Raspberry Pi Foundation:stable [all])
Inst linux-image-6.12.25+rpt-rpi-v8 (1:6.12.25-1+rpt1 Raspberry Pi Foundation:stable [arm64])
Conf curl (8.14.1-2+deb13u1 Debian-Security:13/stable-security [arm64])
"""


def test_parse_apt_simulation() -> None:
    plan = parse_apt_simulation(SIMULATION)
    assert plan["upgrade"][0] == {
        "name": "curl",
        "from": "8.14.1-2",
        "to": "8.14.1-2+deb13u1",
    }
    assert [p["name"] for p in plan["upgrade"]] == [
        "curl",
        "libcurl4t64",
        "raspi-firmware",
    ]
    assert plan["install"] == [
        {"name": "linux-image-6.12.25+rpt-rpi-v8", "to": "1:6.12.25-1+rpt1"}
    ]
    assert plan["remove"] == [
        {"name": "linux-image-6.6.51+rpt-rpi-v8", "from": "1:6.6.51-1+rpt3"}
    ]
    assert plan["kept_back"] == ["libcamera0.3", "rpicam-apps"]
    assert plan["count"] == 5
    assert plan["summary"].startswith("3 upgraded, 1 newly installed")
    assert plan["kernel_or_firmware"] == [
        "linux-image-6.12.25+rpt-rpi-v8",
        "raspi-firmware",
    ]
    assert parse_apt_simulation("0 upgraded, 0 newly installed")["count"] == 0


class FakeSystemd:
    def __init__(self) -> None:
        self.active: set[str] = set()
        self.launched: list[list[str]] = []

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        if cmd[:2] == ["systemctl", "is-active"]:
            on = cmd[2] in self.active
            return subprocess.CompletedProcess(
                cmd, 0 if on else 3, "active\n" if on else "inactive\n", ""
            )
        if cmd[0] == "systemd-run":
            self.launched.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected command {cmd}")


@pytest.fixture
def updater(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OsUpdater:
    monkeypatch.setattr(osupdate, "REBOOT_REQUIRED", tmp_path / "reboot-required")
    monkeypatch.setattr(osupdate, "REBOOT_PKGS", tmp_path / "reboot-required.pkgs")
    cfg = OsUpdateConfig(state_dir=tmp_path / "os")
    return OsUpdater(cfg, FakeSystemd())


def test_start_validates_and_launches(updater: OsUpdater) -> None:
    fake: FakeSystemd = updater._run_cmd  # type: ignore[assignment]
    with pytest.raises(HelperError) as exc:
        updater.start("dist-upgrade; reboot")
    assert exc.value.code == "invalid"
    job = updater.start("upgrade")
    assert job["status"] == "starting" and job["action"] == "upgrade"
    assert "--unit=pimon-os.service" in fake.launched[-1]
    assert fake.launched[-1][-2:] == ["--action", "upgrade"]
    fake.active.add("pimon-os.service")
    with pytest.raises(HelperError) as exc:
        updater.start("refresh")
    assert exc.value.code == "conflict"
    fake.active = {"pimon-deploy.service"}
    with pytest.raises(HelperError) as exc:
        updater.start("refresh")
    assert "deploy" in exc.value.message


def test_reboot(updater: OsUpdater) -> None:
    fake: FakeSystemd = updater._run_cmd  # type: ignore[assignment]
    assert updater.reboot()["rebooting"]
    cmd = fake.launched[-1]
    assert "--on-active=5" in cmd and cmd[-2:] == ["systemctl", "reboot"]
    fake.active.add("pimon-reboot.timer")
    with pytest.raises(HelperError) as exc:
        updater.reboot()
    assert exc.value.code == "conflict"
    updater.cfg.allow_reboot = False
    with pytest.raises(HelperError) as exc:
        updater.reboot()
    assert exc.value.code == "forbidden"


def _fake_apt(
    updater: OsUpdater, monkeypatch: pytest.MonkeyPatch, fail: str | None = None
) -> list[list[str]]:
    ran: list[list[str]] = []

    def exec_(cmd: list[str], logfh: Any, timeout: float) -> int:
        ran.append(cmd)
        logfh.write(f"ran {cmd[0]}\n")
        return 100 if fail and fail in cmd else 0

    def capture(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, SIMULATION, "")

    monkeypatch.setattr(updater, "_exec", exec_)
    monkeypatch.setattr(updater, "_capture", capture)
    return ran


def test_refresh_job_saves_plan(
    updater: OsUpdater, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = _fake_apt(updater, monkeypatch)
    assert updater.run_job("refresh") == 0
    assert ran[0][0] == "apt-get" and ran[0][-1] == "update"
    assert ran[1][:2] == ["apt-get", "-s"] and ran[1][-1] == "full-upgrade"
    st = updater.status()
    assert st["job"]["status"] == "success" and st["plan"]["count"] == 5
    assert st["reboot"] == {"required": False, "packages": []}
    assert "refresh finished" in st["log"]


def test_upgrade_job_runs_noninteractively(
    updater: OsUpdater, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ran = _fake_apt(updater, monkeypatch)
    (tmp_path / "reboot-required").write_text("")
    (tmp_path / "reboot-required.pkgs").write_text("raspi-firmware\nlinux-image\n")
    assert updater.run_job("upgrade") == 0
    assert ran[0] == ["dpkg", "--configure", "-a"]
    upgrade = ran[1]
    assert upgrade[:2] == ["apt-get", "-y"] and upgrade[-1] == "full-upgrade"
    assert "Dpkg::Options::=--force-confold" in upgrade
    st = updater.status()
    assert st["job"]["reboot_required"] is True
    assert st["reboot"]["packages"] == ["linux-image", "raspi-firmware"]


def test_upgrade_job_failure_is_recorded(
    updater: OsUpdater, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_apt(updater, monkeypatch, fail="full-upgrade")
    assert updater.run_job("upgrade") == 1
    job = updater.status()["job"]
    assert job["status"] == "failed" and job["step"] == "apt-get full-upgrade"
    assert "exited 100" in job["error"]


def test_helper_os_ops_disabled() -> None:
    cfg = HelperConfig.model_validate({"os_updates": {"enabled": False}})
    helper = Helper(cfg, runner=FakeSystemd())
    assert helper.handle({"op": "os_status"})["result"] == {"configured": False}
    assert helper.handle({"op": "os_reboot"})["code"] == "forbidden"


def test_helper_os_ops_enabled_by_default(tmp_path: Path) -> None:
    cfg = HelperConfig.model_validate(
        {"backup_dir": str(tmp_path / "b"), "os_updates": {"state_dir": str(tmp_path)}}
    )
    helper = Helper(cfg, runner=FakeSystemd())
    st = helper.handle({"op": "os_status"})["result"]
    assert st["configured"] and st["mode"] == "full-upgrade" and not st["running"]
    assert helper.handle({"op": "os_start", "action": "rm"})["code"] == "invalid"
