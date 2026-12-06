from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from pimon.agent.app import create_app
from pimon.agent.collectors import (
    RateTracker,
    parse_apt_upgradable,
    parse_proc_wireless,
)
from pimon.agent.hardware import decode_revision, parse_cpuinfo
from pimon.agent.vcgencmd import (
    decode_throttled,
    parse_clock_hz,
    parse_mem_mb,
    parse_temp,
    parse_throttled,
    parse_volts,
)

TOKEN = "t" * 40


@pytest.mark.parametrize(
    ("fn", "raw", "expected"),
    [
        (parse_temp, "temp=48.2'C", 48.2),
        (parse_volts, "volt=0.8500V", 0.85),
        (parse_clock_hz, "frequency(48)=1500398464", 1500398464),
        (parse_clock_hz, "frequency(45)=0", 0),
        (parse_mem_mb, "gpu=76M", 76),
        (parse_throttled, "throttled=0x50005", 0x50005),
        (parse_temp, None, None),
        (parse_temp, "garbage", None),
        (parse_throttled, "throttled=zz", None),
    ],
)
def test_vcgencmd_parsers(fn: Any, raw: str | None, expected: object) -> None:
    assert fn(raw) == expected


def test_decode_throttled() -> None:
    d = decode_throttled(0x50005)
    assert d["flags"]["under_voltage"] is True
    assert d["flags"]["throttled"] is True
    assert d["flags"]["arm_freq_capped"] is False
    assert d["flags"]["under_voltage_occurred"] is True
    assert d["flags"]["throttled_occurred"] is True
    assert d["active"] and d["occurred"]
    assert decode_throttled(0)["active"] is False


def test_decode_revision_pi4b() -> None:
    rev = decode_revision("c03114")
    assert rev is not None
    assert rev["board"] == "4B"
    assert rev["processor"] == "BCM2711"
    assert rev["memory_mb"] == 4096
    assert rev["manufacturer"] == "Sony UK"
    assert rev["pcb_revision"] == "1.4"


def test_decode_revision_edge_cases() -> None:
    assert decode_revision(None) is None
    assert decode_revision("xyz") is None
    assert decode_revision("000e") == {"code": "000e", "new_style": False}


def test_parse_cpuinfo() -> None:
    text = (
        "processor\t: 0\nBogoMIPS\t: 108.00\n\n"
        "Hardware\t: BCM2835\nRevision\t: d03114\n"
        "Serial\t\t: 10000000abcdef01\nModel\t\t: Raspberry Pi 4 Model B Rev 1.4\n"
    )
    assert parse_cpuinfo(text) == {
        "hardware": "BCM2835",
        "revision": "d03114",
        "serial": "10000000abcdef01",
        "model": "Raspberry Pi 4 Model B Rev 1.4",
    }


def test_rate_tracker() -> None:
    rt = RateTracker()
    assert rt.rate("x", 100, 10.0) is None
    assert rt.rate("x", 600, 15.0) == 100.0
    # Counter reset is reported as unknown, not negative.
    assert rt.rate("x", 5, 20.0) is None
    assert rt.rate("x", 15, 25.0) == 2.0


def test_parse_apt_upgradable() -> None:
    text = (
        "Listing...\n"
        "libc6/stable-security 2.36-9+deb12u9 arm64 [upgradable from: 2.36-9+deb12u8]\n"
        "raspi-firmware/stable 1:1.20250305-1 all [upgradable from: 1:1.20241126-1]\n"
    )
    pkgs = parse_apt_upgradable(text)
    assert [p["name"] for p in pkgs] == ["libc6", "raspi-firmware"]
    assert pkgs[0]["suite"] == "stable-security"
    assert pkgs[0]["current_version"] == "2.36-9+deb12u8"
    assert pkgs[1]["new_version"] == "1:1.20250305-1"


def test_parse_proc_wireless() -> None:
    text = (
        "Inter-| sta-|   Quality        |   Discarded packets\n"
        " face | tus | link level noise |  nwid  crypt\n"
        " wlan0: 0000   58.  -52.  -256        0      0\n"
    )
    assert parse_proc_wireless(text) == [
        {
            "interface": "wlan0",
            "link_quality": 58.0,
            "signal_dbm": -52.0,
            "noise_dbm": -256.0,
        }
    ]


class FakeSampler:
    info = {"hostname": "pi-test"}

    def snapshot(self) -> dict[str, Any]:
        return {"cpu": {"percent": 12.5}}


def test_agent_api_requires_token() -> None:
    app = create_app(FakeSampler(), TOKEN, manage_sampler=False)  # type: ignore[arg-type]
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/v1/metrics").status_code == 401
        bad = client.get("/api/v1/metrics", headers={"Authorization": "Bearer nope"})
        assert bad.status_code == 401
        ok = client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200
        assert ok.json() == {"cpu": {"percent": 12.5}}
        info = client.get("/api/v1/info", headers={"Authorization": f"Bearer {TOKEN}"})
        assert info.json()["hostname"] == "pi-test"


ADMIN = "a" * 40


class RecordingHelper:
    def __init__(self, error: Any = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self.error = error

    def call(self, request: dict[str, Any]) -> Any:
        self.requests.append(request)
        if self.error:
            raise self.error
        return {"echo": request}


def test_control_api_absent_without_admin_token() -> None:
    app = create_app(FakeSampler(), TOKEN, manage_sampler=False)  # type: ignore[arg-type]
    with TestClient(app) as client:
        auth = {"Authorization": f"Bearer {TOKEN}"}
        assert client.get("/api/v1/services", headers=auth).status_code == 404
        assert (
            client.get("/api/v1/info", headers=auth).json()["control_enabled"] is False
        )


def test_control_api_needs_admin_token_and_relays() -> None:
    helper = RecordingHelper()
    app = create_app(
        FakeSampler(),  # type: ignore[arg-type]
        TOKEN,
        manage_sampler=False,
        admin_token=ADMIN,
        helper=helper,
    )
    admin = {"Authorization": f"Bearer {ADMIN}"}
    with TestClient(app) as client:
        # The monitoring token must not unlock control.
        read_only = {"Authorization": f"Bearer {TOKEN}"}
        assert client.get("/api/v1/services", headers=read_only).status_code == 401
        assert client.get("/api/v1/services").status_code == 401
        assert client.get("/api/v1/services", headers=admin).status_code == 200

        r = client.post(
            "/api/v1/services/unbound/actions/flush_zone",
            headers=admin,
            json={"zone": "lan."},
        )
        assert r.status_code == 200
        assert helper.requests[-1] == {
            "op": "action",
            "service": "unbound",
            "action": "flush_zone",
            "zone": "lan.",
        }
        r = client.put(
            "/api/v1/services/unbound/files/custom",
            headers=admin,
            json={"content": "x\n", "apply": "restart"},
        )
        assert r.status_code == 200
        assert helper.requests[-1]["apply"] == "restart"
        # Path parameters are pattern-checked before reaching the helper.
        bad = client.get("/api/v1/services/..%2Fetc", headers=admin)
        assert bad.status_code in (404, 422)
        r = client.put(
            "/api/v1/services/unbound/files/custom",
            headers=admin,
            json={"content": "x", "apply": "reboot"},
        )
        assert r.status_code == 422


def test_control_api_maps_helper_errors() -> None:
    from pimon.helper.protocol import HelperError

    err = HelperError("rejected", "bad config", {"output": "line 3"})
    app = create_app(
        FakeSampler(),  # type: ignore[arg-type]
        TOKEN,
        manage_sampler=False,
        admin_token=ADMIN,
        helper=RecordingHelper(err),
    )
    with TestClient(app) as client:
        r = client.get(
            "/api/v1/services/unbound", headers={"Authorization": f"Bearer {ADMIN}"}
        )
        assert r.status_code == 422
        assert r.json()["detail"] == {
            "code": "rejected",
            "message": "bad config",
            "output": "line 3",
        }


def test_helper_client_over_unix_socket(tmp_path: Any) -> None:
    """Real socket round trip: HelperClient <-> a server speaking the protocol."""
    import json
    import socket
    import threading

    from pimon.helper.protocol import HelperClient, HelperError

    path = tmp_path / "h.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(2)

    def serve() -> None:
        for reply in (
            {"ok": True, "result": {"pong": True}},
            {"ok": False, "code": "conflict", "message": "changed", "detail": {}},
        ):
            conn, _ = server.accept()
            with conn:
                req = json.loads(conn.makefile("rb").readline())
                assert req["op"] == "ping"
                conn.sendall(json.dumps(reply).encode() + b"\n")

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    client = HelperClient(path, timeout=5)
    assert client.call({"op": "ping"}) == {"pong": True}
    with pytest.raises(HelperError) as exc:
        client.call({"op": "ping"})
    assert exc.value.code == "conflict"
    t.join(5)
    server.close()

    with pytest.raises(HelperError) as exc:
        HelperClient(tmp_path / "missing.sock").call({"op": "ping"})
    assert exc.value.code == "unavailable"


def test_deploy_endpoints_relay() -> None:
    helper = RecordingHelper()
    app = create_app(
        FakeSampler(),  # type: ignore[arg-type]
        TOKEN,
        manage_sampler=False,
        admin_token=ADMIN,
        helper=helper,
    )
    admin = {"Authorization": f"Bearer {ADMIN}"}
    with TestClient(app) as client:
        assert client.get("/api/v1/deploy").status_code == 401
        assert client.get("/api/v1/deploy", headers=admin).status_code == 200
        assert helper.requests[-1] == {"op": "deploy_status"}
        client.post("/api/v1/deploy/check", headers=admin)
        assert helper.requests[-1] == {"op": "deploy_check"}
        sha = "a" * 40
        r = client.post("/api/v1/deploy/start", headers=admin, json={"target_sha": sha})
        assert r.status_code == 200
        assert helper.requests[-1] == {"op": "deploy_start", "target": sha}
        bad = client.post(
            "/api/v1/deploy/start", headers=admin, json={"target_sha": "main"}
        )
        assert bad.status_code == 422


def test_os_endpoints_relay() -> None:
    helper = RecordingHelper()
    app = create_app(
        FakeSampler(),  # type: ignore[arg-type]
        TOKEN,
        manage_sampler=False,
        admin_token=ADMIN,
        helper=helper,
    )
    admin = {"Authorization": f"Bearer {ADMIN}"}
    with TestClient(app) as client:
        assert client.get("/api/v1/os").status_code == 401
        client.get("/api/v1/os", headers=admin)
        assert helper.requests[-1] == {"op": "os_status"}
        client.post("/api/v1/os/actions/refresh", headers=admin)
        assert helper.requests[-1] == {"op": "os_start", "action": "refresh"}
        client.post("/api/v1/os/actions/reboot", headers=admin)
        assert helper.requests[-1] == {"op": "os_reboot"}
        bad = client.post("/api/v1/os/actions/shutdown", headers=admin)
        assert bad.status_code == 422


def test_os_restart_passes_units() -> None:
    helper = RecordingHelper()
    app = create_app(
        FakeSampler(),  # type: ignore[arg-type]
        TOKEN,
        manage_sampler=False,
        admin_token=ADMIN,
        helper=helper,
    )
    admin = {"Authorization": f"Bearer {ADMIN}"}
    with TestClient(app) as client:
        client.post(
            "/api/v1/os/actions/restart",
            headers=admin,
            json={"units": ["unbound.service"]},
        )
        assert helper.requests[-1] == {
            "op": "os_start",
            "action": "restart",
            "units": ["unbound.service"],
        }


def test_stress_endpoints_relay() -> None:
    helper = RecordingHelper()
    app = create_app(
        FakeSampler(),  # type: ignore[arg-type]
        TOKEN,
        manage_sampler=False,
        admin_token=ADMIN,
        helper=helper,
    )
    admin = {"Authorization": f"Bearer {ADMIN}"}
    with TestClient(app) as client:
        assert client.get("/api/v1/stress").status_code == 401
        client.get("/api/v1/stress", headers=admin)
        assert helper.requests[-1] == {"op": "stress_status"}
        client.post(
            "/api/v1/stress/start",
            headers=admin,
            json={"areas": ["cpu", "network"], "hold_s": 300, "peer": "stourport"},
        )
        assert helper.requests[-1] == {
            "op": "stress_start",
            "areas": ["cpu", "network"],
            "hold_s": 300,
            "peer": "stourport",
        }
        client.post("/api/v1/stress/stop", headers=admin)
        assert helper.requests[-1] == {"op": "stress_stop"}


def test_image_endpoints_fetch_from_the_hub_that_asked() -> None:
    helper = RecordingHelper()
    app = create_app(
        FakeSampler(),  # type: ignore[arg-type]
        TOKEN,
        manage_sampler=False,
        admin_token=ADMIN,
        helper=helper,
    )
    admin = {"Authorization": f"Bearer {ADMIN}"}
    body = {
        "disk": "/dev/sda",
        "disk_id": "0123456789abcdef",
        "image_name": "Raspberry Pi OS Lite",
        "source": {
            "port": 8080,
            "image_id": 3,
            "ticket": "T" * 43,
            "sha256": "a" * 64,
            "image_size": 2_000_000_000,
            "compression": "xz",
        },
    }
    with TestClient(app) as client:
        assert client.get("/api/v1/disks").status_code == 401
        client.get("/api/v1/disks", headers=admin)
        assert helper.requests[-1] == {"op": "image_disks"}
        assert client.post("/api/v1/image/start", json=body).status_code == 401
        bad = {**body, "disk": "/dev/sda; rm -rf /"}
        assert (
            client.post("/api/v1/image/start", headers=admin, json=bad).status_code
            == 422
        )
        r = client.post("/api/v1/image/start", headers=admin, json=body)
        assert r.status_code == 200, r.text
        sent = helper.requests[-1]
        # TestClient's peer is "testclient": the address the hub called from.
        assert sent["source"]["url"] == "http://testclient:8080/api/images/blob/3"
        assert sent["source"]["ticket"] == "T" * 43
        assert "port" not in sent["source"] and sent["op"] == "image_start"
        client.post("/api/v1/image/stop", headers=admin)
        assert helper.requests[-1] == {"op": "image_stop"}
