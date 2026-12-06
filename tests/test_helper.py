from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from pimon.helper.config import HelperConfig
from pimon.helper.ops import Helper, parse_systemctl_show, parse_unbound_stats, sha256

SHOW_ACTIVE = (
    "Description=Unbound DNS server\nLoadState=loaded\nActiveState=active\n"
    "SubState=running\nUnitFileState=enabled\nMainPID=812\nNRestarts=0\n"
    "ActiveEnterTimestamp=@1733350000\n"
)
SHOW_FAILED = SHOW_ACTIVE.replace("ActiveState=active", "ActiveState=failed")


class FakeSystem:
    """Stands in for systemctl / unbound-checkconf / unbound-control."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.checkconf_rc = 0
        self.active = True
        # Set to make the unit fail after the next restart/reload (bad config).
        self.fail_after_apply = False
        self.stats = "total.num.queries=120\ntotal.num.cachehits=90\ntime.up=55.5\n"

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        out, rc = "", 0
        if cmd[:2] == ["systemctl", "show"]:
            out = SHOW_ACTIVE if self.active else SHOW_FAILED
        elif cmd[0] == "systemctl" and cmd[1] in ("restart", "reload", "start"):
            if self.fail_after_apply:
                self.active = False
                self.fail_after_apply = False
            else:
                self.active = True
        elif cmd[0] == "systemctl" and cmd[1] == "stop":
            self.active = False
        elif cmd[0] == "unbound-checkconf":
            rc = self.checkconf_rc
            out = "unbound-checkconf: no errors" if rc == 0 else "syntax error line 3"
        elif cmd[0] == "unbound-control":
            out = self.stats if cmd[1] == "stats_noreset" else "ok"
        elif cmd[0] == "journalctl":
            out = "unbound[812]: fatal error"
        return subprocess.CompletedProcess(cmd, rc, out, "")


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Helper, FakeSystem, Path]:
    conf_dir = tmp_path / "unbound.conf.d"
    conf_dir.mkdir()
    cfg = HelperConfig.model_validate(
        {
            "backup_dir": str(tmp_path / "backups"),
            "backups_keep": 3,
            "services": {
                "unbound": {
                    "kind": "unbound",
                    "unit": "unbound.service",
                    "config_files": {
                        "records": str(conf_dir / "pimon-records.conf"),
                        "custom": str(conf_dir / "pimon-custom.conf"),
                    },
                },
                "web": {"unit": "nginx.service"},
            },
        }
    )
    fake = FakeSystem()
    return Helper(cfg, runner=fake, sleep=lambda _s: None), fake, conf_dir


def _ok(resp: dict) -> dict:
    assert resp["ok"], resp
    return resp["result"]


def test_parse_systemctl_show() -> None:
    st = parse_systemctl_show(SHOW_ACTIVE)
    assert st["active_state"] == "active"
    assert st["main_pid"] == 812
    assert st["active_since"] == 1733350000.0
    empty = parse_systemctl_show("ActiveEnterTimestamp=\nMainPID=0\n")
    assert empty["active_since"] is None and empty["main_pid"] is None


def test_parse_unbound_stats_filters() -> None:
    vals = parse_unbound_stats("total.num.queries=5\nthread0.num.queries=5\nbad\n")
    assert vals == {"total.num.queries": 5.0}


def test_list_and_describe(setup: tuple[Helper, FakeSystem, Path]) -> None:
    helper, _, _ = setup
    services = _ok(helper.handle({"op": "list_services"}))["services"]
    assert {s["name"] for s in services} == {"unbound", "web"}
    unbound = _ok(helper.handle({"op": "describe", "service": "unbound"}))
    assert "flush_all" in unbound["actions"]
    assert unbound["stats"]["values"]["total.num.queries"] == 120.0
    web = _ok(helper.handle({"op": "describe", "service": "web"}))
    assert "flush_all" not in web["actions"] and "stats" not in web


def test_unknown_service_and_file(setup: tuple[Helper, FakeSystem, Path]) -> None:
    helper, _, _ = setup
    assert helper.handle({"op": "describe", "service": "sshd"})["code"] == "not_found"
    resp = helper.handle({"op": "read_file", "service": "unbound", "file": "etc"})
    assert resp["code"] == "not_found"
    assert helper.handle({"op": "rm -rf"})["code"] == "invalid"
    assert helper.handle(["not", "a", "dict"])["code"] == "invalid"


def test_actions(setup: tuple[Helper, FakeSystem, Path]) -> None:
    helper, fake, _ = setup
    r = _ok(helper.handle({"op": "action", "service": "unbound", "action": "stop"}))
    assert r["status"]["active_state"] == "failed"  # fake reports non-active
    _ok(helper.handle({"op": "action", "service": "unbound", "action": "restart"}))
    assert ["systemctl", "restart", "unbound.service"] in fake.calls
    _ok(helper.handle({"op": "action", "service": "unbound", "action": "flush_all"}))
    assert ["unbound-control", "flush_zone", "."] in fake.calls
    req = {"op": "action", "service": "unbound", "action": "flush_zone"}
    _ok(helper.handle({**req, "zone": "lan."}))
    assert helper.handle({**req, "zone": "lan; rm -rf /"})["code"] == "invalid"
    web = {"op": "action", "service": "web", "action": "flush_all"}
    assert helper.handle(web)["code"] == "invalid"


def test_restart_that_leaves_unit_down_fails(
    setup: tuple[Helper, FakeSystem, Path],
) -> None:
    helper, fake, _ = setup
    fake.fail_after_apply = True
    resp = helper.handle({"op": "action", "service": "unbound", "action": "restart"})
    assert resp["code"] == "failed"
    assert "fatal error" in resp["detail"]["journal"]


def test_write_validate_apply_and_backup(
    setup: tuple[Helper, FakeSystem, Path],
) -> None:
    helper, fake, conf_dir = setup
    target = conf_dir / "pimon-custom.conf"
    first = _ok(
        helper.handle(
            {
                "op": "write_file",
                "service": "unbound",
                "file": "custom",
                "content": "server:\n  verbosity: 1",
                "expected_sha256": sha256(b""),
                "apply": "reload",
            }
        )
    )
    assert target.read_text() == "server:\n  verbosity: 1\n"  # newline appended
    assert first["backup"] is None and first["validation"]["ran"]
    assert ["unbound-checkconf"] in fake.calls
    assert ["systemctl", "reload", "unbound.service"] in fake.calls
    assert oct(target.stat().st_mode & 0o777) == "0o644"

    read = _ok(
        helper.handle({"op": "read_file", "service": "unbound", "file": "custom"})
    )
    assert read["sha256"] == first["sha256"] and read["exists"]

    for i in range(5):
        cur = _ok(
            helper.handle({"op": "read_file", "service": "unbound", "file": "custom"})
        )
        _ok(
            helper.handle(
                {
                    "op": "write_file",
                    "service": "unbound",
                    "file": "custom",
                    "content": f"# v{i}\n",
                    "expected_sha256": cur["sha256"],
                    "apply": "none",
                }
            )
        )
    backups = sorted((helper.cfg.backup_dir / "unbound").glob("custom.*.conf"))
    assert len(backups) == 3  # pruned to backups_keep
    assert backups[-1].read_text() == "# v3\n"


def test_write_conflict(setup: tuple[Helper, FakeSystem, Path]) -> None:
    helper, _, conf_dir = setup
    (conf_dir / "pimon-custom.conf").write_text("changed on the Pi\n")
    resp = helper.handle(
        {
            "op": "write_file",
            "service": "unbound",
            "file": "custom",
            "content": "x\n",
            "expected_sha256": sha256(b""),
        }
    )
    assert resp["code"] == "conflict"
    assert (conf_dir / "pimon-custom.conf").read_text() == "changed on the Pi\n"


def test_write_rejected_by_validation_restores(
    setup: tuple[Helper, FakeSystem, Path],
) -> None:
    helper, fake, conf_dir = setup
    target = conf_dir / "pimon-custom.conf"
    target.write_text("good\n")
    fake.checkconf_rc = 1
    resp = helper.handle(
        {
            "op": "write_file",
            "service": "unbound",
            "file": "custom",
            "content": "bad\n",
            "apply": "reload",
        }
    )
    assert resp["code"] == "rejected"
    assert "syntax error" in resp["detail"]["output"]
    assert target.read_text() == "good\n"
    assert not any(c[:2] == ["systemctl", "reload"] for c in fake.calls)


def test_write_new_file_rejected_is_removed(
    setup: tuple[Helper, FakeSystem, Path],
) -> None:
    helper, fake, conf_dir = setup
    fake.checkconf_rc = 1
    req = {"op": "write_file", "service": "unbound", "file": "records"}
    resp = helper.handle({**req, "content": "bad\n"})
    assert resp["code"] == "rejected"
    assert not (conf_dir / "pimon-records.conf").exists()


def test_write_apply_failure_rolls_back(
    setup: tuple[Helper, FakeSystem, Path],
) -> None:
    helper, fake, conf_dir = setup
    target = conf_dir / "pimon-custom.conf"
    target.write_text("good\n")
    fake.fail_after_apply = True
    resp = helper.handle(
        {
            "op": "write_file",
            "service": "unbound",
            "file": "custom",
            "content": "passes checkconf but breaks startup\n",
            "apply": "restart",
        }
    )
    assert resp["code"] == "failed"
    assert resp["detail"]["rolled_back"] is True
    assert resp["detail"]["recovery"]["ok"] is True
    assert target.read_text() == "good\n"
    assert fake.active


def test_reload_skipped_when_stopped(setup: tuple[Helper, FakeSystem, Path]) -> None:
    helper, fake, _ = setup
    fake.active = False
    r = _ok(
        helper.handle(
            {
                "op": "write_file",
                "service": "unbound",
                "file": "custom",
                "content": "x\n",
                "apply": "reload",
            }
        )
    )
    assert "skipped" in r["applied"]
    assert not any(c[:2] == ["systemctl", "reload"] for c in fake.calls)


def test_write_limits_and_symlinks(
    setup: tuple[Helper, FakeSystem, Path], tmp_path: Path
) -> None:
    helper, _, conf_dir = setup
    base = {"op": "write_file", "service": "unbound", "file": "custom"}
    too_big = "x" * (helper.cfg.max_file_bytes + 1)
    assert helper.handle({**base, "content": too_big})["code"] == "invalid"
    assert helper.handle({**base, "content": "a\x00b"})["code"] == "invalid"
    assert helper.handle({**base, "content": "x", "apply": "rm"})["code"] == "invalid"
    secret = tmp_path / "secret"
    secret.write_text("root only\n")
    (conf_dir / "pimon-custom.conf").symlink_to(secret)
    resp = helper.handle({"op": "read_file", "service": "unbound", "file": "custom"})
    assert resp["code"] == "invalid"
    assert helper.handle({**base, "content": "x\n"})["code"] == "invalid"
    assert secret.read_text() == "root only\n"


def test_config_rejects_bad_values() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        HelperConfig.model_validate({"services": {"x": {"unit": "evil; rm"}}})
    with pytest.raises(ValidationError):
        HelperConfig.model_validate(
            {"services": {"x": {"unit": "a.service", "config_files": {"f": "rel"}}}}
        )
    with pytest.raises(ValidationError):
        HelperConfig.model_validate({"services": {"Bad Name": {"unit": "a.service"}}})
    with pytest.raises(ValidationError):
        HelperConfig.model_validate({"services": {"x": {"unit": "a.service", "y": 1}}})


# ---------------------------------------------------------------- client


def _flaky_helper(sock_path: Path, drop: int, seen: list[bytes]) -> None:
    """Answer like the helper, but close the first `drop` connections unanswered
    (what systemd does past the socket's MaxConnections)."""
    import json
    import socket
    import threading

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(8)

    def run() -> None:
        n = 0
        while True:
            conn, _ = srv.accept()
            with conn:
                data = b""
                while chunk := conn.recv(65536):
                    data += chunk
                seen.append(data)
                n += 1
                if n > drop:
                    conn.sendall(json.dumps({"ok": True, "result": n}).encode())

    threading.Thread(target=run, daemon=True).start()


def test_client_retries_read_only_requests_the_helper_dropped(tmp_path: Path) -> None:
    from pimon.helper.protocol import HelperClient

    seen: list[bytes] = []
    _flaky_helper(tmp_path / "h.sock", drop=2, seen=seen)
    client = HelperClient(tmp_path / "h.sock", timeout=5)
    assert client.call({"op": "image_status"}) == 3
    assert len(seen) == 3


def test_client_never_resends_a_request_that_changes_things(tmp_path: Path) -> None:
    from pimon.helper.protocol import HelperClient, HelperError

    seen: list[bytes] = []
    _flaky_helper(tmp_path / "h.sock", drop=1, seen=seen)
    client = HelperClient(tmp_path / "h.sock", timeout=5)
    with pytest.raises(HelperError) as err:
        client.call({"op": "image_start", "request": {}})
    assert err.value.code == "unavailable" and len(seen) == 1


def test_helper_socket_allows_a_node_pages_worth_of_requests() -> None:
    unit = Path("deploy/systemd/pimon-helper.socket").read_text()
    limit = int(unit.split("MaxConnections=")[1].split()[0])
    assert limit >= 8
