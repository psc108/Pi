"""Failed systemd units: agent detail, helper inspect/restart/clear, hub page API."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pimon.agent import collectors
from pimon.agent.app import create_app as create_agent
from pimon.helper.config import HelperConfig, UnitsConfig
from pimon.helper.ops import Helper
from pimon.helper.protocol import READ_ONLY_OPS, HelperError
from pimon.helper.units import (
    UNIT_RE,
    UnitsController,
    parse_show,
    restart_refusal,
    settled_ok,
)
from pimon.hub.app import create_app as create_hub
from pimon.hub.auth import hash_password, required_role
from pimon.hub.config import HubConfig

SHOW = """\
Id=unbound.service
Description=Unbound DNS server
LoadState=loaded
ActiveState=failed
SubState=failed
Result=exit-code
Type=notify
NRestarts=5
InactiveEnterTimestamp=@1734567890
StateChangeTimestamp=@1734567891
FragmentPath=/usr/lib/systemd/system/unbound.service
TriggeredBy=
CanStart=yes
RefuseManualStart=no

Id=pimon-helper@7-10.0.0.1:9101-10.0.0.2:5555.service
Description=pimon privileged helper (one request)
LoadState=loaded
ActiveState=failed
SubState=failed
Result=timeout
Type=simple
NRestarts=0
InactiveEnterTimestamp=
StateChangeTimestamp=@1734560000
FragmentPath=/etc/systemd/system/pimon-helper@.service
TriggeredBy=pimon-helper.socket
CanStart=yes
RefuseManualStart=no
"""


def test_parse_show_blocks() -> None:
    units = parse_show(SHOW)
    assert [u["unit"] for u in units] == [
        "unbound.service",
        "pimon-helper@7-10.0.0.1:9101-10.0.0.2:5555.service",
    ]
    u = units[0]
    assert u["result"] == "exit-code" and u["n_restarts"] == 5
    assert u["failed_at"] == 1734567890.0 and u["can_start"] is True
    # No inactive timestamp: falls back to the last state change.
    assert units[1]["failed_at"] == 1734560000.0
    assert units[1]["triggered_by"] == ["pimon-helper.socket"]


@pytest.mark.parametrize(
    "name",
    [
        "unbound.service",
        "-.mount",
        r"systemd-fsck@dev-disk-by\x2duuid-1234.service",
        "getty@tty1.service",
        "apt-daily.timer",
        "run-r1234.scope",
    ],
)
def test_unit_names_accepted(name: str) -> None:
    assert UNIT_RE.match(name)


@pytest.mark.parametrize(
    "name",
    ["unbound", "a/b.service", "x;reboot.service", "a b.service", "x.conf", ""],
)
def test_unit_names_refused(name: str) -> None:
    assert not UNIT_RE.match(name)


def test_restart_refusals() -> None:
    by_name = {u["unit"]: u for u in parse_show(SHOW)}
    assert restart_refusal("unbound.service", by_name["unbound.service"]) is None
    helper_unit = "pimon-helper@7-10.0.0.1:9101-10.0.0.2:5555.service"
    assert "clear" in (restart_refusal(helper_unit, by_name[helper_unit]) or "")
    base = {**by_name["unbound.service"], "triggered_by": []}
    assert "by hand" in (restart_refusal("run-r1.scope", base) or "")
    assert "D-Bus" in (restart_refusal("dbus.service", base) or "")
    assert "refuses" in (
        restart_refusal("x.service", {**base, "can_start": False}) or ""
    )
    # Instance of an Accept=yes socket, not named pimon-helper.
    sock = {**base, "triggered_by": ["sshd.socket"]}
    assert "socket" in (restart_refusal("sshd@3-1.2.3.4:22.service", sock) or "")


def test_settled_ok() -> None:
    st = {"active_state": "active", "sub_state": "running", "result": "success"}
    assert settled_ok(st)
    assert settled_ok({**st, "active_state": "inactive", "sub_state": "dead"})
    assert not settled_ok({**st, "active_state": "failed", "result": "exit-code"})
    assert not settled_ok(
        {**st, "active_state": "activating", "sub_state": "auto-restart"}
    )
    assert settled_ok({**st, "active_state": "activating", "sub_state": "start"})


# ---------------------------------------------------------------- helper


def _show(unit: str, state: str, result: str = "success", sub: str = "") -> str:
    return (
        f"Id={unit}\nDescription=Test\nLoadState=loaded\nActiveState={state}\n"
        f"SubState={sub or state}\nResult={result}\nType=simple\nNRestarts=0\n"
        "InactiveEnterTimestamp=@100\nStateChangeTimestamp=@100\n"
        "FragmentPath=/etc/systemd/system/x.service\nTriggeredBy=\n"
        "CanStart=yes\nRefuseManualStart=no\n"
    )


class FakeSystemctl:
    """A unit that is failed until restarted, then `after` (default active)."""

    def __init__(self, unit: str = "unbound.service", after: str = "active") -> None:
        self.unit = unit
        self.state = "failed"
        self.after = after
        self.restart_rc = 0
        self.loaded = True
        self.unload_on_reset = False
        self.calls: list[list[str]] = []

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        ok = subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["systemctl", "show"]:
            assert cmd[-2] == "--"
            if not self.loaded:
                out = f"Id={cmd[-1]}\nLoadState=not-found\nActiveState=inactive\n"
                return subprocess.CompletedProcess(cmd, 0, out, "")
            result = "exit-code" if self.state == "failed" else "success"
            return subprocess.CompletedProcess(
                cmd, 0, _show(cmd[-1], self.state, result), ""
            )
        if cmd[:2] == ["systemctl", "reset-failed"]:
            assert cmd[-2] == "--"
            if self.state == "failed":
                self.state = "inactive"
            if self.unload_on_reset:
                self.loaded = False
            return ok
        if cmd[:2] == ["systemctl", "restart"]:
            assert cmd[-2] == "--"
            if self.restart_rc:
                self.state = "failed"
                return subprocess.CompletedProcess(
                    cmd, self.restart_rc, "", "Job for x failed."
                )
            self.state = self.after
            return ok
        if cmd[:2] == ["systemctl", "status"]:
            return subprocess.CompletedProcess(cmd, 3, "● unbound.service", "")
        if cmd[0] == "journalctl":
            assert cmd[1] == f"--unit={self.unit}"
            return subprocess.CompletedProcess(cmd, 0, "fatal: bad config\n", "")
        raise AssertionError(f"unexpected command {cmd}")


def _ctl(fake: FakeSystemctl) -> UnitsController:
    return UnitsController(UnitsConfig(settle_s=0), fake, sleep=lambda _: None)


def test_restart_failed_unit() -> None:
    fake = FakeSystemctl()
    res = _ctl(fake).restart("unbound.service")
    assert res["status"]["active_state"] == "active"
    verbs = [c[1] for c in fake.calls if c[0] == "systemctl"]
    # The start limit is cleared before the restart, then the state checked.
    assert verbs == ["show", "reset-failed", "restart", "show"]


def test_restart_refuses_a_unit_that_is_not_failed() -> None:
    fake = FakeSystemctl()
    fake.state = "active"
    with pytest.raises(HelperError) as exc:
        _ctl(fake).restart("unbound.service")
    assert exc.value.code == "conflict"
    assert not any(c[1] in ("restart", "reset-failed") for c in fake.calls)


def test_restart_refuses_listed_units() -> None:
    fake = FakeSystemctl("pimon-helper@1-a.service")
    with pytest.raises(HelperError) as exc:
        _ctl(fake).restart("pimon-helper@1-a.service")
    assert exc.value.code == "forbidden"
    assert not any(c[1] == "restart" for c in fake.calls)


def test_restart_that_fails_again_returns_the_log() -> None:
    fake = FakeSystemctl()
    fake.restart_rc = 1
    with pytest.raises(HelperError) as exc:
        _ctl(fake).restart("unbound.service")
    assert exc.value.code == "failed"
    assert "exited 1" in exc.value.message
    assert "bad config" in exc.value.detail["journal"]
    assert exc.value.detail["status"]["active_state"] == "failed"


def test_restart_that_dies_after_starting_is_a_failure() -> None:
    fake = FakeSystemctl(after="failed")
    with pytest.raises(HelperError) as exc:
        _ctl(fake).restart("unbound.service")
    assert "did not come back" in exc.value.message


def test_oneshot_that_ran_cleanly_is_a_success() -> None:
    fake = FakeSystemctl("apt-daily.service", after="inactive")
    res = _ctl(fake).restart("apt-daily.service")
    assert res["status"]["active_state"] == "inactive"


def test_reset_clears_and_handles_transient_units() -> None:
    fake = FakeSystemctl("run-r1.scope")
    fake.unload_on_reset = True
    res = _ctl(fake).reset("run-r1.scope")
    assert res["status"] is None
    assert ["systemctl", "reset-failed", "--", "run-r1.scope"] in fake.calls


def test_leading_dash_is_never_an_option() -> None:
    fake = FakeSystemctl("-.mount")
    _ctl(fake).restart("-.mount")
    for cmd in fake.calls:
        if cmd[0] == "systemctl":
            assert cmd.index("--") == len(cmd) - 2


def test_inspect_unknown_unit() -> None:
    fake = FakeSystemctl()
    fake.loaded = False
    with pytest.raises(HelperError) as exc:
        _ctl(fake).inspect("nope.service")
    assert exc.value.code == "not_found"


def test_helper_dispatch_and_disable(tmp_path: Path) -> None:
    fake = FakeSystemctl()
    cfg = HelperConfig(backup_dir=tmp_path / "b", units=UnitsConfig(settle_s=0))
    helper = Helper(cfg, runner=fake, sleep=lambda _: None)
    resp = helper.handle({"op": "unit_inspect", "unit": "unbound.service"})
    assert resp["ok"], resp
    r = resp["result"]
    assert r["can_restart"] and "bad config" in r["journal"]
    resp = helper.handle({"op": "unit_restart", "unit": "x;reboot.service"})
    assert resp == {**resp, "ok": False, "code": "invalid"}
    assert helper.handle({"op": "unit_restart", "unit": "unbound.service"})["ok"]
    assert "unit_inspect" in READ_ONLY_OPS and "unit_restart" not in READ_ONLY_OPS

    off = HelperConfig(backup_dir=tmp_path / "b", units=UnitsConfig(enabled=False))
    resp = Helper(off, runner=fake).handle({"op": "unit_reset", "unit": "a.service"})
    assert resp["code"] == "forbidden"


# ---------------------------------------------------------------- agent


def test_agent_failed_unit_details(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], timeout: float = 20.0) -> str | None:
        seen.append(cmd)
        return SHOW

    monkeypatch.setattr(collectors, "_run", fake_run)
    assert collectors.failed_unit_details([]) == []
    assert collectors.failed_unit_details(None) is None
    assert seen == []
    out = collectors.failed_unit_details(["unbound.service", "pimon-helper@7.service"])
    assert out is not None and out[0]["unit"] == "unbound.service"
    assert out[0]["result"] == "exit-code" and "fragment_path" not in out[0]
    assert out[0]["restart_refusal"] is None
    assert "clear" in out[1]["restart_refusal"]
    assert seen[0][-3:] == ["--", "unbound.service", "pimon-helper@7.service"]


class _Sampler:
    info: dict[str, Any] = {}

    def __init__(self) -> None:
        self.refreshed = 0

    def snapshot(self) -> dict[str, Any]:
        return {}

    def slow_once(self) -> None:
        self.refreshed += 1


class _Helper:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def call(self, request: dict[str, Any]) -> Any:
        self.requests.append(request)
        if request["unit"] == "bad.service":
            raise HelperError("failed", "did not come back", {"journal": "boom"})
        return {"ok": True}


def test_agent_unit_endpoints() -> None:
    sampler, helper = _Sampler(), _Helper()
    app = create_agent(
        sampler,  # type: ignore[arg-type]
        "t" * 40,
        manage_sampler=False,
        admin_token="a" * 40,
        helper=helper,
    )
    admin = {"Authorization": f"Bearer {'a' * 40}"}
    with TestClient(app) as client:
        assert client.post("/api/v1/units/x.service/restart").status_code == 401
        client.get(r"/api/v1/units/systemd-fsck@x\x2d1.service", headers=admin)
        assert helper.requests[-1] == {
            "op": "unit_inspect",
            "unit": r"systemd-fsck@x\x2d1.service",
        }
        assert sampler.refreshed == 0
        client.post("/api/v1/units/unbound.service/restart", headers=admin)
        assert helper.requests[-1] == {"op": "unit_restart", "unit": "unbound.service"}
        client.post("/api/v1/units/unbound.service/reset", headers=admin)
        assert helper.requests[-1]["op"] == "unit_reset"
        # The failed list is re-read after every action, failed or not.
        r = client.post("/api/v1/units/bad.service/restart", headers=admin)
        assert r.status_code == 502 and r.json()["detail"]["journal"] == "boom"
        assert sampler.refreshed == 3
        before = len(helper.requests)
        assert (
            client.post("/api/v1/units/x.conf/restart", headers=admin).status_code
            == 422
        )
        r = client.post("/api/v1/units/unbound.service/stop", headers=admin)
        assert r.status_code in (404, 405, 422)
        assert len(helper.requests) == before


# ---------------------------------------------------------------- hub

TOKEN, ADMIN, PW = "s" * 40, "a" * 40, "a-long-test-password"
DETAILS = [
    {
        "unit": "unbound.service",
        "description": "Unbound DNS server",
        "result": "exit-code",
        "failed_at": 1734567890.0,
    }
]


def _hub_config(tmp_path: Path) -> HubConfig:
    (tmp_path / "t").write_text(TOKEN)
    (tmp_path / "a").write_text(ADMIN)
    node = {"token_file": str(tmp_path / "t"), "admin_token_file": str(tmp_path / "a")}
    return HubConfig.model_validate(
        {
            "database": str(tmp_path / "hub.db"),
            "auth": {"username": "admin", "password_hash": hash_password(PW)},
            "nodes": [
                {"name": "pi1", "url": "http://pi1:9101", **node},
                {"name": "pi2", "url": "http://pi2:9101", **node},
            ],
        }
    )


def _agents(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/metrics":
            system: dict[str, Any] = {"failed_units": [], "failed_unit_details": []}
            if request.url.host == "pi1":
                # One unit with detail, one an older agent sent by name only.
                names = ["unbound.service", "old.service"]
                system = {"failed_units": names, "failed_unit_details": DETAILS}
            return httpx.Response(
                200, json={"timestamp": time.time(), "system": system}
            )
        if path == "/api/v1/info":
            return httpx.Response(200, json={"hostname": request.url.host})
        seen.append(request)
        if path.endswith("/restart") and "unbound" in path:
            return httpx.Response(200, json={"unit": "unbound.service"})
        detail = {"code": "failed", "message": "did not come back"}
        return httpx.Response(502, json={"detail": detail})

    return httpx.MockTransport(handler)


def test_hub_failed_units_page_api(tmp_path: Path) -> None:
    import base64

    seen: list[httpx.Request] = []
    app = create_hub(_hub_config(tmp_path), transport=_agents(seen))
    cred = base64.b64encode(f"admin:{PW}".encode()).decode()
    h = {"Authorization": f"Basic {cred}"}
    csrf = {**h, "X-Pimon-Request": "1"}
    with TestClient(app) as client:
        deadline = time.time() + 5
        while time.time() < deadline:
            data = client.get("/api/failed-units", headers=h).json()
            if all(n["units"] is not None for n in data["nodes"]):
                break
            time.sleep(0.05)
        by_node = {n["node"]: n for n in data["nodes"]}
        assert by_node["pi2"]["units"] == []
        units = by_node["pi1"]["units"]
        assert units[0]["result"] == "exit-code"
        assert units[1] == {"unit": "old.service"}
        assert by_node["pi1"]["control"] is True
        node = client.get("/api/nodes", headers=h).json()["nodes"][0]
        assert node["failed_unit_names"] == ["unbound.service", "old.service"]

        # Names with "@" and "\" reach the agent intact.
        client.get(r"/api/nodes/pi1/units/fsck@x\x2d1.service", headers=h)
        assert seen[-1].url.raw_path.decode().endswith("/units/fsck@x%5Cx2d1.service")

        r = client.post("/api/nodes/pi1/units/unbound.service/restart", headers=h)
        assert r.status_code == 403  # no CSRF header
        r = client.post("/api/nodes/pi1/units/unbound.service/restart", headers=csrf)
        assert r.status_code == 200
        r = client.post("/api/nodes/pi1/units/old.service/reset", headers=csrf)
        assert r.status_code == 502
        r = client.post("/api/nodes/pi1/units/x.service/stop", headers=csrf)
        assert r.status_code in (404, 405, 422)

        audit = client.get("/api/audit?node=pi1&service=units", headers=h).json()
        assert [(e["action"], e["ok"]) for e in audit["entries"]] == [
            ("clear old.service", False),
            ("restart unbound.service", True),
        ]


def test_unit_roles() -> None:
    assert required_role("GET", "/api/failed-units") == "viewer"
    # A unit's journal can hold anything a service logs.
    assert required_role("GET", "/api/nodes/pi1/units/unbound.service") == "admin"
    assert required_role("POST", "/api/nodes/pi1/units/x.service/restart") == "admin"
