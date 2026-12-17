"""Catalogue items, and installing and removing them on a node."""

from __future__ import annotations

import json
import stat
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import pimon.helper.catalogue as mod
from pimon.catalogue import (
    ITEMS_DIR,
    OptionError,
    check_source,
    load_item,
    load_items,
)
from pimon.helper.catalogue import UNIT, CatalogueController
from pimon.helper.config import CatalogueConfig, HelperConfig
from pimon.helper.ops import Helper
from pimon.helper.protocol import HelperError

SECRET = "correct-horse-battery"

ITEM = """\
name: Widget
version: "1.0"
category: Test
summary: A widget server
packages: [widget-server, widget-common]
units: [widget.service]
ports:
  - {port: 4242, label: widgets}
options:
  - {key: region, label: Region, default: RegionOne, pattern: "[A-Za-z0-9]+"}
  - {key: workers, label: Workers, type: int, default: 2, min: 1, max: 8}
  - {key: debug, label: Debug, type: bool}
  - {key: backend, label: Backend, type: choice, choices: [a, b], default: a}
  - {key: note, label: Note, required: false}
  - {key: password, label: Admin password, type: secret}
"""
INSTALL = """\
#!/usr/bin/env bash
set -euo pipefail
echo "install ${OPT_REGION} ${OPT_WORKERS} ${OPT_DEBUG} [${OPT_NOTE}]"
echo "password is ${OPT_PASSWORD}"
cat "${ITEM_DIR}/widget.conf"
"""


def make_item(root: Path, name: str = "widget", text: str = ITEM) -> Path:
    path = root / name
    path.mkdir(parents=True)
    (path / "item.yaml").write_text(text)
    (path / "install.sh").write_text(INSTALL)
    (path / "remove.sh").write_text('echo "removing ${OPT_REGION}"\n')
    (path / "widget.conf").write_text("conf-from-item\n")
    return path


# ------------------------------------------------------------ definitions


def test_shipped_items_are_all_valid() -> None:
    dirs = [p for p in ITEMS_DIR.iterdir() if p.is_dir()]
    for path in dirs:
        load_item(path)  # raises with the reason
        for script in path.glob("*.sh"):
            subprocess.run(["bash", "-n", str(script)], check=True)
    assert set(load_items()) == {p.name for p in dirs}


def test_a_broken_item_is_left_out(tmp_path: Path) -> None:
    make_item(tmp_path)
    make_item(tmp_path, "broken", "name: Broken\npackages: ['--purge']\n")
    assert list(load_items(tmp_path)) == ["widget"]
    assert load_items(tmp_path / "missing") == {}


def test_revision_follows_every_file(tmp_path: Path) -> None:
    path = make_item(tmp_path)
    before = load_item(path).revision
    (path / "widget.conf").write_text("changed\n")
    assert load_item(path).revision != before


def test_options_are_checked_and_defaulted(tmp_path: Path) -> None:
    item = load_item(make_item(tmp_path))
    assert item.check_options({"password": SECRET, "note": ""}) == {
        "region": "RegionOne",
        "workers": 2,
        "debug": False,
        "backend": "a",
        "password": SECRET,
    }
    for bad in (
        {},  # password is required
        {"password": "short"},
        {"password": SECRET + "\nmore"},
        {"password": SECRET, "region": "a; rm -rf /"},
        {"password": SECRET, "workers": 9},
        {"password": SECRET, "workers": True},
        {"password": SECRET, "backend": "c"},
        {"password": SECRET, "extra": "x"},
    ):
        with pytest.raises(OptionError) as e:
            item.check_options(bad)
        assert SECRET not in str(e.value)


def test_source_must_be_a_network() -> None:
    assert check_source("192.168.1.7/24") == "192.168.1.0/24"
    for bad in ("0.0.0.0/0", "::/0", "lan", "1.2.3.4; reboot"):
        with pytest.raises(OptionError):
            check_source(bad)


# ------------------------------------------------------------ on the node


class FakeNode:
    """Answers systemctl, dpkg-query, ufw status and systemd-run."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.active: set[str] = set()
        self.loaded: dict[str, str] = {}  # unit -> its file
        self.packages: set[str] = set()
        self.launch_rc = 0

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        out, rc = "", 0
        if cmd[:2] == ["systemctl", "is-active"]:
            out = "".join(
                f"{'active' if u in self.active else 'inactive'}\n" for u in cmd[2:]
            )
        elif cmd[:2] == ["systemctl", "show"]:
            path = self.loaded.get(cmd[2])
            state = "loaded" if path else "not-found"
            out = f"LoadState={state}\nFragmentPath={path or ''}\n"
        elif cmd[0] == "dpkg-query":
            out = "".join(f"{p} installed\n" for p in cmd[3:] if p in self.packages)
        elif cmd[0] == "ufw":
            out = "Status: active\n"
        elif cmd[0] == "systemd-run":
            rc = self.launch_rc
        return subprocess.CompletedProcess(cmd, rc, out, "")


@pytest.fixture
def node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[CatalogueController, FakeNode, Path]:
    items = tmp_path / "items"
    make_item(items)
    # Stand-ins for what the job executes, recording their arguments.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("apt-get", "ufw", "journalctl"):
        stub = bindir / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> {tmp_path}/ran\n')
        stub.chmod(0o755)
    monkeypatch.setattr(mod, "_PATH", f"{bindir}:/usr/bin:/bin")
    fake = FakeNode()
    ctl = CatalogueController(
        CatalogueConfig(state_dir=tmp_path / "state"),
        fake,
        items_dir=items,
        sleep=lambda _: None,
    )
    return ctl, fake, tmp_path / "ran"


def start(ctl: CatalogueController, **kw: Any) -> dict[str, Any]:
    rev = load_items(ctl.items_dir)["widget"].revision
    args = {"options": {"password": SECRET}, "allow_from": "192.168.1.0/24", **kw}
    return ctl.install("widget", rev, args["options"], args["allow_from"])


def finish(fake: FakeNode) -> None:
    fake.active.add("widget.service")
    fake.loaded["widget.service"] = "/usr/lib/systemd/system/widget.service"
    fake.packages |= {"widget-server", "widget-common"}


def test_install(node: tuple[CatalogueController, FakeNode, Path]) -> None:
    ctl, fake, ran = node
    fake.packages.add("widget-common")  # was here first
    job = start(ctl)
    assert job["status"] == "starting"
    launch = next(c for c in fake.calls if c[0] == "systemd-run")
    assert f"--unit={UNIT}" in launch and "--property=RuntimeMaxSec=1800" in launch
    assert SECRET not in " ".join(launch)
    assert stat.S_IMODE(ctl.request_file.stat().st_mode) == 0o600

    fake.active.add("widget.service")
    assert ctl.run_job() == 0
    assert not ctl.request_file.exists()
    st = ctl.status()
    assert st["job"]["status"] == "success" and not st["running"]
    entry = st["installed"]["widget"]
    assert entry["state"] == "installed"
    assert entry["packages_added"] == ["widget-server"]
    assert entry["units"] == [{"unit": "widget.service", "state": "active"}]
    assert "password" not in entry["options"] and entry["options"]["workers"] == 2
    # The script saw its options and files; the password stays out of every file.
    assert "install RegionOne 2 false []" in st["log"]
    assert "conf-from-item" in st["log"] and "password is ********" in st["log"]
    for f in ctl.cfg.state_dir.iterdir():
        assert f.is_file() and SECRET not in f.read_text()
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    cmds = ran.read_text().splitlines()
    assert cmds[0].endswith(" update")
    assert cmds[1].endswith(" install --no-install-recommends widget-server")
    assert cmds[2] == (
        "ufw allow from 192.168.1.0/24 to any port 4242 proto tcp comment pimon widget"
    )


def test_ports_stay_closed_without_a_source(
    node: tuple[CatalogueController, FakeNode, Path],
) -> None:
    ctl, fake, ran = node
    start(ctl, allow_from=None)
    finish(fake)
    assert ctl.run_job() == 0
    assert "ufw" not in (ran.read_text() if ran.exists() else "")
    assert "stay closed" in ctl.status()["log"]


CLUSTER = """\
name: Cluster
version: "1"
summary: A clustered thing
ports:
  - {port: 4242}
  - {port: 4567, from_option: members}
  - {proto: vrrp, from_option: members}
options:
  - {key: members, label: Members, type: addresses, required: false}
"""


def test_cluster_ports_open_first_and_only_to_members(
    node: tuple[CatalogueController, FakeNode, Path],
) -> None:
    ctl, _, ran = node
    path = make_item(ctl.items_dir, "cluster", CLUSTER)
    (path / "install.sh").write_text(f'echo "script ${{OPT_MEMBERS}}" >> {ran}\n')
    item = load_item(path)

    def install(members: str) -> list[str]:
        ran.write_text("")
        ctl.install("cluster", item.revision, {"members": members}, "192.168.1.0/24")
        assert ctl.run_job() == 0
        return [x.replace("to any port ", "") for x in ran.read_text().splitlines()]

    assert install(" 10.0.0.1 10.0.0.2,10.0.0.1") == [
        "ufw allow from 10.0.0.1 4567 proto tcp comment pimon cluster",
        "ufw allow from 10.0.0.2 4567 proto tcp comment pimon cluster",
        "ufw allow from 10.0.0.1 to any proto vrrp comment pimon cluster",
        "ufw allow from 10.0.0.2 to any proto vrrp comment pimon cluster",
        "script 10.0.0.1,10.0.0.2",
        "ufw allow from 192.168.1.0/24 4242 proto tcp comment pimon cluster",
    ]
    # A changed list only touches what changed.
    assert install("10.0.0.1,10.0.0.3") == [
        "ufw allow from 10.0.0.3 4567 proto tcp comment pimon cluster",
        "ufw allow from 10.0.0.3 to any proto vrrp comment pimon cluster",
        "script 10.0.0.1,10.0.0.3",
        "ufw delete allow from 10.0.0.2 4567 proto tcp",
        "ufw delete allow from 10.0.0.2 to any proto vrrp",
    ]
    with pytest.raises(HelperError, match="must be IP addresses"):
        install("pi-db1")


def test_remove_takes_only_what_the_install_added(
    node: tuple[CatalogueController, FakeNode, Path],
) -> None:
    ctl, fake, ran = node
    fake.packages.add("widget-common")
    start(ctl)
    fake.active.add("widget.service")
    assert ctl.run_job() == 0
    finish(fake)
    ran.unlink()
    rev = load_items(ctl.items_dir)["widget"].revision
    ctl.remove("widget", rev)
    assert ctl.run_job() == 0
    st = ctl.status()
    assert st["installed"] == {} and "removing RegionOne" in st["log"]
    ufw, apt = ran.read_text().splitlines()
    assert ufw == "ufw delete allow from 192.168.1.0/24 to any port 4242 proto tcp"
    assert apt.endswith(" remove widget-server")


def test_remove_leaves_packages_another_item_uses(
    node: tuple[CatalogueController, FakeNode, Path],
) -> None:
    ctl, fake, ran = node
    make_item(
        ctl.items_dir, "other", "name: O\nversion: '1'\nsummary: o\n"
        "packages: [widget-common]\n",
    )  # fmt: skip
    start(ctl)
    fake.active.add("widget.service")
    assert ctl.run_job() == 0
    finish(fake)
    items = load_items(ctl.items_dir)
    ctl.install("other", items["other"].revision, {}, None)
    # other's install.sh wants OPT_REGION; a failed install still counts.
    assert ctl.run_job() == 1
    ran.unlink()
    ctl.remove("widget", items["widget"].revision)
    assert ctl.run_job() == 0
    assert ran.read_text().splitlines()[-1].endswith(" remove widget-server")
    # The last item using the shared package now owns it.
    assert ctl.status()["installed"]["other"]["packages_added"] == ["widget-common"]


def test_failed_install_is_recorded_and_can_be_retried(
    node: tuple[CatalogueController, FakeNode, Path],
) -> None:
    ctl, fake, _ = node
    start(ctl)
    assert ctl.run_job() == 1  # the unit never comes up
    st = ctl.status()
    assert st["job"]["status"] == "failed"
    assert "widget.service (inactive)" in st["job"]["error"]
    assert st["installed"]["widget"]["state"] == "failed"
    # Its own half-finished install isn't mistaken for someone else's.
    finish(fake)
    start(ctl)
    assert ctl.run_job() == 0
    entry = ctl.status()["installed"]["widget"]
    assert entry["state"] == "installed" and entry["error"] is None
    assert entry["packages_added"] == ["widget-common", "widget-server"]


def test_a_failing_script_fails_the_job(
    node: tuple[CatalogueController, FakeNode, Path],
) -> None:
    ctl, _, _ = node
    script = ctl.items_dir / "widget" / "install.sh"
    script.write_text('echo "bad ${OPT_PASSWORD}" >&2\nexit 7\n')
    start(ctl)
    assert ctl.run_job() == 1
    st = ctl.status()
    assert "install.sh exited 7" in st["job"]["error"]
    assert "bad ********" in st["log"]


def test_a_daemon_left_behind_does_not_hang_the_job(
    node: tuple[CatalogueController, FakeNode, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctl, fake, _ = node
    script = ctl.items_dir / "widget" / "install.sh"
    script.write_text("sleep 30 &\necho started\n")
    start(ctl)
    fake.active.add("widget.service")
    began = time.monotonic()
    assert ctl.run_job() == 0
    assert time.monotonic() - began < 20


def test_software_set_up_by_hand_is_left_alone(
    node: tuple[CatalogueController, FakeNode, Path],
) -> None:
    ctl, fake, _ = node
    finish(fake)
    with pytest.raises(HelperError) as e:
        start(ctl)
    assert e.value.code == "conflict" and "left alone" in e.value.message
    # An init script left by a removed package is not an installed service.
    fake.loaded["widget.service"] = "/run/systemd/generator.late/widget.service"
    start(ctl)


def test_refusals(node: tuple[CatalogueController, FakeNode, Path]) -> None:
    ctl, fake, _ = node
    for args, code in (
        (("nope", "0" * 64, {}, None), "not_found"),
        (("../widget", "0" * 64, {}, None), "not_found"),
        (("widget", "0" * 64, {}, None), "conflict"),  # hub has another version
    ):
        with pytest.raises(HelperError) as e:
            ctl.install(*args)
        assert e.value.code == code
    with pytest.raises(HelperError, match="required"):
        start(ctl, options={})
    with pytest.raises(HelperError, match="every address"):
        start(ctl, allow_from="0.0.0.0/0")
    with pytest.raises(HelperError, match="not installed here"):
        ctl.remove("widget", load_items(ctl.items_dir)["widget"].revision)
    for unit in (UNIT, "pimon-os.service", "pimon-deploy.service"):
        fake.active = {unit}
        with pytest.raises(HelperError, match="is running"):
            start(ctl)
    fake.active = set()
    ctl.cfg.enabled = False
    with pytest.raises(HelperError, match="disabled"):
        start(ctl)


def test_launch_failure_leaves_no_secret_behind(
    node: tuple[CatalogueController, FakeNode, Path],
) -> None:
    ctl, fake, _ = node
    fake.launch_rc = 1
    with pytest.raises(HelperError, match="could not start"):
        start(ctl)
    assert not ctl.request_file.exists()
    assert ctl.status()["job"]["status"] == "failed"


def test_an_interrupted_job_reads_as_failed(
    node: tuple[CatalogueController, FakeNode, Path],
) -> None:
    ctl, fake, _ = node
    start(ctl)
    assert ctl.status()["running"]  # just launched, unit not up yet
    job = json.loads(ctl.job_file.read_text())
    ctl.job_file.write_text(json.dumps({**job, "started": time.time() - 60}))
    st = ctl.status()
    assert not st["running"] and st["job"]["status"] == "failed"
    fake.active.add(UNIT)
    assert ctl.status()["running"]


def test_helper_ops(tmp_path: Path) -> None:
    cfg = HelperConfig.model_validate(
        {
            "backup_dir": str(tmp_path / "backups"),
            "catalogue": {"state_dir": str(tmp_path / "c")},
        }
    )
    helper = Helper(cfg, runner=FakeNode())
    r = helper.handle({"op": "catalogue_status"})
    assert r["ok"] and r["result"]["installed"] == {}
    r = helper.handle({"op": "catalogue_remove", "item": "x", "revision": "y"})
    assert not r["ok"]
    cfg.catalogue.enabled = False
    assert not helper.handle({"op": "catalogue_status"})["ok"]


@pytest.mark.parametrize("module", ["osupdate", "stress", "imaging", "deploy"])
def test_other_jobs_know_about_the_catalogue(module: str) -> None:
    """They all wait for a catalogue job, as it waits for them."""
    src = (Path(mod.__file__).parent / f"{module}.py").read_text()
    assert "CATALOGUE_UNIT" in src or UNIT in src


# ------------------------------------------------------------ hub and agent


def test_agent_passes_requests_to_the_helper() -> None:
    from test_agent import ADMIN, TOKEN, FakeSampler, RecordingHelper

    from pimon.agent.app import create_app

    helper = RecordingHelper()
    app = create_app(
        FakeSampler(),  # type: ignore[arg-type]
        TOKEN,
        manage_sampler=False,
        admin_token=ADMIN,
        helper=helper,
    )
    auth = {"Authorization": f"Bearer {ADMIN}"}
    body = {"revision": "a" * 64, "options": {"n": 3, "on": True, "s": "3"}}
    with TestClient(app) as c:
        url = "/api/v1/catalogue/widget/install"
        assert c.post(url, json=body).status_code == 401
        assert c.post(url, json=body, headers=auth).status_code == 200
        assert (
            c.post("/api/v1/catalogue/widget/x", json=body, headers=auth).status_code
            == 422
        )
    sent = helper.requests[-1]
    assert sent["op"] == "catalogue_install" and sent["item"] == "widget"
    assert sent["options"] == {"n": 3, "on": True, "s": "3"}


def test_hub_checks_proxies_and_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_auth_proxy import _as, _cfg

    import pimon.hub.control as control
    from pimon.hub.app import create_app

    make_item(tmp_path / "items")
    items = load_items(tmp_path / "items")
    monkeypatch.setattr(control, "load_items", lambda: items)
    seen: list[httpx.Request] = []

    def agent(request: httpx.Request) -> httpx.Response:
        if "/catalogue" in request.url.path:
            seen.append(request)
        return httpx.Response(200, json={"status": "starting"})

    app = create_app(_cfg(tmp_path), transport=httpx.MockTransport(agent))
    admin, viewer = _as("paul", "admins"), _as("vi", "viewers")
    url = "/api/nodes/pi1/catalogue"
    with TestClient(app, client=("127.0.0.1", 1)) as c:
        got = c.get("/api/catalogue", headers=viewer).json()["items"]
        assert [i["id"] for i in got] == ["widget"]
        assert c.get(url, headers=viewer).status_code == 403
        assert c.get(url, headers=admin).status_code == 200
        seen.clear()
        ok = {"options": {"password": SECRET}, "allow_from": "192.168.1.9/24"}
        assert c.post(f"{url}/widget/install", json=ok, headers=viewer).status_code == (
            403
        )
        bad = c.post(f"{url}/widget/install", json={"options": {}}, headers=admin)
        assert bad.status_code == 422 and "Admin password" in bad.json()["detail"]
        assert c.post(f"{url}/nope/install", json=ok, headers=admin).status_code == 404
        assert seen == []  # nothing reached the Pi
        assert (
            c.post(f"{url}/widget/install", json=ok, headers=admin).status_code == 200
        )
        sent = json.loads(seen[-1].content)
        assert sent["revision"] == items["widget"].revision
        assert sent["allow_from"] == "192.168.1.0/24"
        assert sent["options"]["region"] == "RegionOne"
        assert c.post(f"{url}/widget/remove", headers=admin).status_code == 200
    for f in (tmp_path / "db").iterdir():
        if f.is_file():
            assert SECRET.encode() not in f.read_bytes()
