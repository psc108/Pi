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


def _proc(root: Path, pid: int, comm: str, cgroup: str, maps: list[str]) -> None:
    d = root / str(pid)
    d.mkdir(parents=True)
    (d / "comm").write_text(comm + "\n")
    (d / "cgroup").write_text(f"0::{cgroup}\n")
    (d / "maps").write_text("\n".join(maps) + "\n")


OLD_SSL = (
    "7f1-7f2 r-xp 00000000 b3:02 1234 /usr/lib/aarch64-linux-gnu/libssl.so.3 (deleted)"
)
NEW_SSL = "7f1-7f2 r-xp 00000000 b3:02 1299 /usr/lib/aarch64-linux-gnu/libssl.so.3"
SHM = "7f3-7f4 rw-s 00000000 00:1a 99 /dev/shm/sem.x (deleted)"
DATA = "7f5-7f6 r--p 00000000 b3:02 77 /usr/share/glib-2.0/schemas/gschemas.compiled (deleted)"


@pytest.fixture
def proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "proc"
    _proc(root, 1, "systemd", "/init.scope", [NEW_SSL])
    _proc(root, 954, "unbound", "/system.slice/unbound.service", [OLD_SSL])
    _proc(root, 3106, "squid", "/system.slice/squid.service", [OLD_SSL])
    _proc(root, 3110, "squid", "/system.slice/squid.service", [OLD_SSL])
    _proc(root, 881, "mariadbd", "/system.slice/mariadb.service", [NEW_SSL, SHM, DATA])
    _proc(
        root,
        4000,
        "dconf-service",
        "/user.slice/user-1000.slice/user@1000.service/app.slice/dconf.service",
        [OLD_SSL],
    )
    _proc(root, 500, "dbus-daemon", "/system.slice/dbus.service", [OLD_SSL])
    _proc(
        root,
        1382,
        "sudo",
        "/user.slice/user-1000.slice/session-3.scope",
        [OLD_SSL],
    )
    _proc(root, 2000, "python3", "/system.slice/pimon-agent.service", [OLD_SSL])
    _proc(
        root,
        300,
        "systemd-udevd",
        "/system.slice/systemd-udevd.service/udev",
        [OLD_SSL],
    )
    (root / "self").mkdir()
    monkeypatch.setattr(osupdate, "PROC", root)
    return root


def test_find_stale_groups_by_unit(proc: Path) -> None:
    stale = {e["unit"]: e for e in osupdate.find_stale()}
    # mariadb only has a deleted shm segment, systemd the new library: not stale
    assert set(stale) == {
        "unbound.service",
        "squid.service",
        "dbus.service",
        "user:session-3.scope",
        "user:dconf.service",
        "pimon-agent.service",
        "systemd-udevd.service",
    }
    assert stale["squid.service"]["pids"] == [3106, 3110]
    assert stale["squid.service"]["commands"] == ["squid"]
    assert stale["unbound.service"]["files"] == ["libssl.so.3"]
    assert stale["unbound.service"]["restartable"]
    assert not stale["dbus.service"]["restartable"]
    assert "reboot" in stale["dbus.service"]["note"]
    assert not stale["user:session-3.scope"]["restartable"]
    assert not stale["user:dconf.service"]["restartable"]
    # restartable first
    assert stale["systemd-udevd.service"]["restartable"]
    assert [e["restartable"] for e in osupdate.find_stale()] == [
        True,
        True,
        True,
        True,
        False,
        False,
        False,
    ]


def test_restart_only_stale_restartable_units(updater: OsUpdater, proc: Path) -> None:
    fake: FakeSystemd = updater._run_cmd  # type: ignore[assignment]
    for bad, why in (
        ([], "list"),
        (["ssh.service"], "not running outdated"),
        (["dbus.service"], "not restarted here"),
        (["unbound.service; reboot"], "list"),
    ):
        with pytest.raises(HelperError) as exc:
            updater.start("restart", bad)
        assert why in exc.value.message
    job = updater.start(
        "restart", ["pimon-agent.service", "unbound.service", "squid.service"]
    )
    assert job["units"] == ["squid.service", "unbound.service", "pimon-agent.service"]
    assert fake.launched[-1][-2:] == [
        "--units",
        "squid.service,unbound.service,pimon-agent.service",
    ]


def test_restart_job_restarts_in_order_and_reports_failures(
    updater: OsUpdater, proc: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[list[str]] = []

    def exec_(cmd: list[str], logfh: Any, timeout: float) -> int:
        ran.append(cmd)
        return 1 if cmd[-1] == "squid.service" and cmd[1] == "restart" else 0

    monkeypatch.setattr(updater, "_exec", exec_)
    rc = updater.run_job("restart", ["pimon-agent.service", "squid.service"])
    assert rc == 1
    restarts = [c for c in ran if c[1] == "restart"]
    assert restarts == [
        ["systemctl", "restart", "squid.service"],
        ["systemctl", "restart", "pimon-agent.service"],
    ]
    st = updater.status()
    assert st["job"]["status"] == "failed" and "squid.service" in st["job"]["error"]
    assert "still running outdated code" in st["log"]
    assert updater.run_job("restart", ["init.scope"]) == 0
    assert ["systemctl", "daemon-reexec"] in ran
