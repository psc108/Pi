from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from pimon.helper.config import WToolsConfig
from pimon.helper.protocol import HelperError
from pimon.helper.wtools import UNIT, WToolsController


class FakeSystemd:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.active = False

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        out, rc = "", 0
        if cmd[:2] == ["systemctl", "is-active"]:
            out, rc = ("active\n", 0) if self.active else ("inactive\n", 3)
        elif cmd[0] == "systemd-run":
            self.active = True
        elif cmd[1:2] == ["--version"]:
            out = "tool 1.2.3\nextra line\n"
        return subprocess.CompletedProcess(cmd, rc, out, "")


@pytest.fixture
def ctl(tmp_path: Path) -> tuple[WToolsController, FakeSystemd, dict[str, str]]:
    cfg = WToolsConfig(state_dir=tmp_path / "wtools")
    fake = FakeSystemd()
    present = {"apt-get": "/usr/bin/apt-get"}  # no tools installed yet
    c = WToolsController(
        cfg, fake, config_path=tmp_path / "helper.yaml",
        which=lambda n: present.get(n),
    )  # fmt: skip
    return c, fake, present


def test_status_lists_the_catalogue(
    ctl: tuple[WToolsController, FakeSystemd, dict[str, str]],
) -> None:
    c, _fake, present = ctl
    st = c.status()
    assert st["configured"] and st["can_manage"] and st["job"] is None
    keys = {t["key"] for t in st["tools"]}
    assert keys == {
        "tcpdump",
        "tshark",
        "aircrack-ng",
        "hcxdumptool",
        "hcxtools",
        "gpsd",
    }
    assert all(t["installed"] is False for t in st["tools"])
    dual = {t["key"] for t in st["tools"] if t["dual_use"]}
    assert dual == {"aircrack-ng", "hcxdumptool", "hcxtools"}
    # Mark one present: it reports installed with a one-line version.
    present["tcpdump"] = "/usr/bin/tcpdump"
    st = c.status()
    td = next(t for t in st["tools"] if t["key"] == "tcpdump")
    assert td["installed"] and td["version"] == "tool 1.2.3"


def test_install_rejects_unknown_tool(
    ctl: tuple[WToolsController, FakeSystemd, dict[str, str]],
) -> None:
    c, _fake, _present = ctl
    with pytest.raises(HelperError) as e:
        c.install(["tcpdump", "nmap"])
    assert e.value.code == "invalid"


def test_install_rejects_empty(
    ctl: tuple[WToolsController, FakeSystemd, dict[str, str]],
) -> None:
    c, _fake, _present = ctl
    with pytest.raises(HelperError) as e:
        c.install([])
    assert e.value.code == "invalid"


def test_install_launches_job_and_status_tracks_it(
    ctl: tuple[WToolsController, FakeSystemd, dict[str, str]],
) -> None:
    c, fake, _present = ctl
    st = c.install(["tcpdump", "tshark", "tcpdump"])  # dedupes
    assert st["status"] == "running" and st["tools"] == ["tcpdump", "tshark"]
    launch = next(x for x in fake.calls if x and x[0] == "systemd-run")
    assert f"--unit={UNIT}" in launch and "run-job" in launch
    fake.active = True
    assert c.status()["job"]["running"] is True
    # A second job is refused while one runs.
    with pytest.raises(HelperError) as e:
        c.remove(["tshark"])
    assert e.value.code == "conflict"


def test_run_job_install_invokes_apt(
    ctl: tuple[WToolsController, FakeSystemd, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pimon.helper.wtools as mod

    c, _fake, _present = ctl
    c.cfg.state_dir.mkdir(parents=True, exist_ok=True)
    c._job_file.write_text(
        json.dumps({"action": "install", "tools": ["tshark", "aircrack-ng"],
                    "status": "running"})  # fmt: skip
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda cmd, **kw: calls.append(list(cmd))  # noqa: E731
        or subprocess.CompletedProcess(cmd, 0, "ok", ""),
    )
    assert c.run_job() == 0
    assert c._job_status()["status"] == "success"
    install = next(x for x in calls if x[:3] == ["apt-get", "install", "-y"])
    assert "tshark" in install and "aircrack-ng" in install
    # tshark present -> preseed wireshark-common before installing.
    assert ["debconf-set-selections"] in calls


def test_run_job_remove_invokes_apt_remove(
    ctl: tuple[WToolsController, FakeSystemd, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pimon.helper.wtools as mod

    c, _fake, _present = ctl
    c.cfg.state_dir.mkdir(parents=True, exist_ok=True)
    c._job_file.write_text(
        json.dumps({"action": "remove", "tools": ["tcpdump"], "status": "running"})
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda cmd, **kw: calls.append(list(cmd))  # noqa: E731
        or subprocess.CompletedProcess(cmd, 0, "removed", ""),
    )
    assert c.run_job() == 0
    assert c._job_status()["status"] == "success"
    assert ["apt-get", "remove", "-y", "tcpdump"] in calls
    # A remove must never run apt-get install.
    assert not any(x[:2] == ["apt-get", "install"] for x in calls)


def test_run_job_reports_failure(
    ctl: tuple[WToolsController, FakeSystemd, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pimon.helper.wtools as mod

    c, _fake, _present = ctl
    c.cfg.state_dir.mkdir(parents=True, exist_ok=True)
    c._job_file.write_text(
        json.dumps({"action": "install", "tools": ["tcpdump"], "status": "running"})
    )
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, "", "E: no"
        ),  # noqa: E731
    )
    assert c.run_job() == 1
    assert c._job_status()["status"] == "failed"
