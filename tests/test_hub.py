from __future__ import annotations

import base64
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pimon.hub.app import create_app
from pimon.hub.auth import hash_password, verify_password
from pimon.hub.config import HubConfig
from pimon.hub.poller import Poller
from pimon.hub.store import Store, flatten_metrics

TOKEN = "s" * 40

SNAPSHOT = {
    "timestamp": 0,
    "uptime_s": 3600,
    "cpu": {"percent": 20.0, "load": {"1m": 0.5}, "freq_mhz": {"current": 1500}},
    "thermal": {"soc_c": 51.0},
    "memory": {"percent": 40.0, "swap": {"percent": 0.0}},
    "disks": [{"mountpoint": "/", "percent": 33.0}],
    "network": [
        {"name": "lo", "rx_bps": 999.0, "tx_bps": 999.0},
        {"name": "eth0", "rx_bps": 100.0, "tx_bps": 50.0},
        {"name": "wlan0", "rx_bps": 10.0, "tx_bps": None},
    ],
    "disk_io": [{"read_bps": 1.0, "write_bps": 2.0}],
    "power": {
        "volts": {"core": 0.85},
        "throttled": {"active": False, "occurred": True},
    },
    "clocks_mhz": {"arm": 1500.0, "core": 500.0},
    "wireless": [{"signal_dbm": -55.0}],
    "system": {"updates": {"count": 3}, "failed_units": [], "reboot_required": False},
}


def test_flatten_metrics() -> None:
    flat = flatten_metrics(SNAPSHOT)
    assert flat["net.rx_bps"] == 110.0  # loopback excluded
    assert flat["net.tx_bps"] == 50.0
    assert flat["disk.root_percent"] == 33.0
    assert flat["power.throttled"] == 0.0
    assert flat["thermal.soc_c"] == 51.0
    assert "swap.percent" in flat
    assert flatten_metrics({}) == {}


def test_store_history_and_prune(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.db")
    now = time.time()
    for i in range(10):
        store.write("pi", now - 100 + i * 10, {"cpu.percent": float(i)})
    hist = store.history("pi", ["cpu.percent", "missing"], since=now - 200)
    assert len(hist["cpu.percent"]) == 10
    assert hist["missing"] == []
    assert store.prune(now - 50) == 5
    assert (
        len(store.history("pi", ["cpu.percent"], since=now - 200)["cpu.percent"]) == 5
    )
    store.close()


def test_store_downsamples(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.db")
    now = time.time()
    for i in range(3000):
        store.write("pi", now - 3000 + i, {"m": 1.0})
    assert len(store.history("pi", ["m"], since=now - 3000)["m"]) <= 601
    store.close()


def test_password_hash_roundtrip() -> None:
    encoded = hash_password("correct horse battery")
    assert verify_password("correct horse battery", encoded)
    assert not verify_password("wrong", encoded)
    assert not verify_password("x", "garbage")


def _config(tmp_path: Path, **extra: object) -> HubConfig:
    token_file = tmp_path / "pi1.token"
    token_file.write_text(TOKEN)
    token_file.chmod(0o600)
    return HubConfig.model_validate(
        {
            "database": str(tmp_path / "hub.db"),
            "nodes": [
                {
                    "name": "pi1",
                    "url": "http://pi1:9101",
                    "token_file": str(token_file),
                },
                {
                    "name": "pi2",
                    "url": "http://pi2:9101",
                    "token_file": str(token_file),
                },
            ],
            **extra,
        }
    )


def _transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "pi2":
            raise httpx.ConnectError("connection refused", request=request)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401)
        if request.url.path == "/api/v1/metrics":
            return httpx.Response(200, json={**SNAPSHOT, "timestamp": time.time()})
        if request.url.path == "/api/v1/info":
            return httpx.Response(
                200, json={"hostname": "pi1", "model": "Raspberry Pi 4 Model B"}
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.mark.anyio
async def test_poller_marks_online_and_offline(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    store = Store(cfg.database)
    poller = Poller(cfg, store, transport=_transport())
    await poller.poll_all()
    assert poller.nodes["pi1"].online
    assert poller.nodes["pi1"].info == {
        "hostname": "pi1",
        "model": "Raspberry Pi 4 Model B",
    }
    assert not poller.nodes["pi2"].online
    assert "ConnectError" in (poller.nodes["pi2"].last_error or "")
    hist = store.history("pi1", ["cpu.percent"], since=time.time() - 60)
    assert hist["cpu.percent"][0][1] == 20.0
    await poller.stop()
    store.close()


def test_hub_api(tmp_path: Path) -> None:
    app = create_app(_config(tmp_path, poll_interval_s=1), transport=_transport())
    with TestClient(app) as client:
        # The poller's first cycle runs as soon as the lifespan starts.
        for _ in range(50):
            body = client.get("/api/nodes").json()
            if any(n["online"] for n in body["nodes"]):
                break
            time.sleep(0.05)
        nodes = {n["name"]: n for n in body["nodes"]}
        assert nodes["pi1"]["online"] and nodes["pi1"]["updates"] == 3
        assert not nodes["pi2"]["online"]

        detail = client.get("/api/nodes/pi1").json()
        assert detail["info"]["hostname"] == "pi1"
        hist = client.get("/api/nodes/pi1/history?metrics=cpu.percent&minutes=5").json()
        assert hist["series"]["cpu.percent"]
        assert client.get("/api/nodes/nope").status_code == 404
        assert client.get("/").status_code == 200


def test_hub_basic_auth(tmp_path: Path) -> None:
    pw = "a-long-test-password"
    cfg = _config(
        tmp_path, auth={"username": "admin", "password_hash": hash_password(pw)}
    )
    app = create_app(cfg, transport=_transport())
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/nodes").status_code == 401
        good = base64.b64encode(f"admin:{pw}".encode()).decode()
        bad = base64.b64encode(b"admin:wrong").decode()
        assert (
            client.get(
                "/api/nodes", headers={"Authorization": f"Basic {bad}"}
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/api/nodes", headers={"Authorization": f"Basic {good}"}
            ).status_code
            == 200
        )


def test_config_rejects_duplicates(tmp_path: Path) -> None:
    from pydantic import ValidationError

    node = {"name": "a", "url": "http://a:1", "token_file": "/x"}
    with pytest.raises(ValidationError):
        HubConfig.model_validate({"nodes": [node, node]})
    with pytest.raises(ValidationError):
        HubConfig.model_validate({"nodes": [{**node, "url": "a:1"}]})


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
