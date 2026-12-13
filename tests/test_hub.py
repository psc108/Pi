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
        js = client.get("/app.js")
        assert js.headers["cache-control"] == "no-cache"
        assert (
            client.get(
                "/app.js", headers={"If-None-Match": js.headers["etag"]}
            ).status_code
            == 304
        )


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


def _router_config(tmp_path: Path) -> HubConfig:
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
                    "admin_token_file": str(token_file),
                },
            ],
        }
    )


def _router_transport(clients: list[dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401)
        if request.url.path == "/api/v1/metrics":
            return httpx.Response(200, json={**SNAPSHOT, "timestamp": time.time()})
        if request.url.path == "/api/v1/info":
            return httpx.Response(200, json={"hostname": "pi1"})
        if request.url.path == "/api/v1/router/clients":
            return httpx.Response(200, json={"clients": clients, "count": len(clients)})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.mark.anyio
async def test_poll_router_records_client_traffic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pimon.hub.poller as pmod

    clock = [time.time()]
    monkeypatch.setattr(pmod.time, "time", lambda: clock[0])
    cfg = _router_config(tmp_path)
    store = Store(cfg.database)
    clients = [
        {
            "mac": "AA:BB:CC:00:00:01",
            "hostname": "phone",
            "ip": "192.168.1.5",
            "wan_bytes_recv": 1000,
            "wan_bytes_sent": 200,
        },
        {
            "mac": "AA:BB:CC:00:00:02",
            "hostname": "idle",
            "ip": "0.0.0.0",
            "wan_bytes_recv": 0,
            "wan_bytes_sent": 0,
        },
    ]
    poller = Poller(cfg, store, transport=_router_transport(clients))
    await poller.poll_all()  # marks pi1 online
    await poller.poll_router(poller.nodes["pi1"])
    assert poller.nodes["pi1"].router_enabled is True
    # second poll, 300 s later, with higher counters so there is a delta
    clock[0] += 300
    clients[0]["wan_bytes_recv"] = 4000
    clients[0]["wan_bytes_sent"] = 700
    await poller.poll_router(poller.nodes["pi1"])
    usage = store.client_usage("pi1", since=clock[0] - 3600)
    by = {c["mac"]: c for c in usage["clients"]}
    assert by["AA:BB:CC:00:00:01"]["rx"] == 3000
    assert by["AA:BB:CC:00:00:01"]["tx"] == 500
    # the all-zero idle device was never stored
    assert "AA:BB:CC:00:00:02" not in by
    await poller.stop()
    store.close()


@pytest.mark.anyio
async def test_poll_router_reconciles_when_due(tmp_path: Path) -> None:
    """When the router has active block intent, each poll re-applies it."""
    cfg = _router_config(tmp_path)
    store = Store(cfg.database)
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/metrics":
            return httpx.Response(200, json={**SNAPSHOT, "timestamp": time.time()})
        if request.url.path == "/api/v1/info":
            return httpx.Response(200, json={"hostname": "pi1"})
        if request.url.path == "/api/v1/router/clients":
            return httpx.Response(
                200, json={"clients": [], "count": 0, "reconcile_due": True}
            )
        if request.url.path == "/api/v1/router/reconcile":
            posted.append(request.url.path)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    poller = Poller(cfg, store, transport=httpx.MockTransport(handler))
    await poller.poll_all()
    await poller.poll_router(poller.nodes["pi1"])
    assert posted == ["/api/v1/router/reconcile"]  # reconcile was triggered
    await poller.stop()
    store.close()


@pytest.mark.anyio
async def test_poll_router_disables_on_403(tmp_path: Path) -> None:
    cfg = _router_config(tmp_path)
    store = Store(cfg.database)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/metrics":
            return httpx.Response(200, json={**SNAPSHOT, "timestamp": time.time()})
        if request.url.path == "/api/v1/info":
            return httpx.Response(200, json={"hostname": "pi1"})
        if request.url.path == "/api/v1/router/clients":
            return httpx.Response(403, json={"detail": "router disabled"})
        return httpx.Response(404)

    poller = Poller(cfg, store, transport=httpx.MockTransport(handler))
    await poller.poll_all()
    assert poller.nodes["pi1"].online
    await poller.poll_router(poller.nodes["pi1"])
    assert poller.nodes["pi1"].router_enabled is False
    await poller.stop()
    store.close()


ADMIN = "a" * 40
PW = "a-long-test-password"
RECORDS_TEXT = (
    "# Managed by pimon\nserver:\n"
    '    local-data: "nas.lan. 3600 IN A 192.168.1.20"\n'
)


def _control_config(tmp_path: Path, auth: bool = True) -> HubConfig:
    token_file = tmp_path / "pi1.token"
    token_file.write_text(TOKEN)
    admin_file = tmp_path / "pi1.admin.token"
    admin_file.write_text(ADMIN)
    extra: dict = {}
    if auth:
        extra["auth"] = {"username": "admin", "password_hash": hash_password(PW)}
    return HubConfig.model_validate(
        {
            "database": str(tmp_path / "hub.db"),
            "poll_interval_s": 60,
            "nodes": [
                {
                    "name": "pi1",
                    "url": "http://pi1:9101",
                    "token_file": str(token_file),
                    "admin_token_file": str(admin_file),
                }
            ],
            **extra,
        }
    )


def _control_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    import json

    files = {"records": RECORDS_TEXT}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in ("/api/v1/metrics", "/api/v1/info"):
            return httpx.Response(200, json={**SNAPSHOT, "timestamp": time.time()})
        seen.append(request)
        if request.headers.get("authorization") != f"Bearer {ADMIN}":
            return httpx.Response(401)
        if path == "/api/v1/services/unbound/actions/restart":
            return httpx.Response(200, json={"action": "restart", "output": ""})
        if path == "/api/v1/services/unbound/actions/stop":
            detail = {"code": "failed", "message": "systemctl stop exited 1"}
            return httpx.Response(502, json={"detail": detail})
        if path.startswith("/api/v1/services/unbound/files/"):
            fid = path.rsplit("/", 1)[1]
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "file": fid,
                        "path": f"/etc/unbound/unbound.conf.d/pimon-{fid}.conf",
                        "exists": True,
                        "content": files.get(fid, ""),
                        "sha256": "0" * 64,
                    },
                )
            body = json.loads(request.content)
            files[fid] = body["content"]
            return httpx.Response(
                200, json={"sha256": "1" * 64, "previous_sha256": "0" * 64}
            )
        return httpx.Response(404, json={"detail": "Not Found"})

    return httpx.MockTransport(handler)


def _basic() -> dict[str, str]:
    cred = base64.b64encode(f"admin:{PW}".encode()).decode()
    return {"Authorization": f"Basic {cred}"}


def test_control_disabled_without_hub_auth(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    app = create_app(
        _control_config(tmp_path, auth=False), transport=_control_transport(seen)
    )
    with TestClient(app) as client:
        assert client.get("/api/nodes").json()["nodes"][0]["control"] is False
        r = client.get("/api/nodes/pi1/services")
        assert r.status_code == 404 and "auth" in r.json()["detail"]
    assert seen == []


def test_control_proxy_csrf_and_audit(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    app = create_app(_control_config(tmp_path), transport=_control_transport(seen))
    h = _basic()
    csrf = {**h, "X-Pimon-Request": "1"}
    with TestClient(app) as client:
        assert client.get("/api/nodes", headers=h).json()["nodes"][0]["control"]

        # Missing CSRF header: refused before reaching the agent.
        r = client.post("/api/nodes/pi1/services/unbound/actions/restart", headers=h)
        assert r.status_code == 403 and seen == []

        r = client.post("/api/nodes/pi1/services/unbound/actions/restart", headers=csrf)
        assert r.status_code == 200
        assert seen[-1].headers["authorization"] == f"Bearer {ADMIN}"

        r = client.post("/api/nodes/pi1/services/unbound/actions/stop", headers=csrf)
        assert r.status_code == 502
        assert r.json()["detail"]["code"] == "failed"

        rec = client.get("/api/nodes/pi1/services/unbound/unbound-records", headers=h)
        assert rec.status_code == 200
        body = rec.json()
        assert body["records"]["records"][0]["name"] == "nas.lan."
        body["records"]["records"].append(
            {"name": "pi.lan", "type": "A", "value": "192.168.1.182", "ptr": True}
        )
        r = client.put(
            "/api/nodes/pi1/services/unbound/unbound-records",
            headers=csrf,
            json={
                "records": body["records"],
                "expected_sha256": body["sha256"],
                "apply": "reload",
            },
        )
        assert r.status_code == 200, r.text
        sent = seen[-1].content.decode()
        assert "pi.lan. 3600 IN A 192.168.1.182" in sent
        assert "local-data-ptr" in sent

        # Form values are validated by the hub before anything is sent.
        before = len(seen)
        bad = {"records": [{"name": "x.lan", "type": "A", "value": "1.2.3.4\nx"}]}
        r = client.put(
            "/api/nodes/pi1/services/unbound/unbound-records",
            headers=csrf,
            json={"records": bad},
        )
        assert r.status_code == 422 and len(seen) == before

        audit = client.get("/api/audit?node=pi1", headers=h).json()["entries"]
        assert [(e["action"], e["ok"]) for e in audit] == [
            ("edit records (reload)", True),
            ("stop", False),
            ("restart", True),
        ]
        assert all(e["user"] == "admin" for e in audit)

        # The agent lacking a control API gets a clear message.
        r = client.get("/api/nodes/pi1/services", headers=h)
        assert r.status_code == 404 and "admin_token_file" in r.json()["detail"]


def test_control_unparseable_records(tmp_path: Path) -> None:
    global RECORDS_TEXT
    seen: list[httpx.Request] = []
    original = RECORDS_TEXT
    RECORDS_TEXT = 'server:\n    include: "/etc/x"\n'
    try:
        app = create_app(_control_config(tmp_path), transport=_control_transport(seen))
        with TestClient(app) as client:
            r = client.get(
                "/api/nodes/pi1/services/unbound/unbound-records", headers=_basic()
            )
            assert r.status_code == 422
            assert r.json()["detail"]["code"] == "unparseable"
            assert r.json()["detail"]["line"] == 2
    finally:
        RECORDS_TEXT = original


def test_deploy_proxy_csrf_and_audit(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/api/v1/metrics", "/api/v1/info"):
            return httpx.Response(200, json={**SNAPSHOT, "timestamp": time.time()})
        seen.append(request)
        if request.url.path == "/api/v1/deploy":
            return httpx.Response(200, json={"configured": True, "running": False})
        if request.url.path == "/api/v1/deploy/start":
            return httpx.Response(200, json={"status": "starting"})
        return httpx.Response(404, json={"detail": "Not Found"})

    app = create_app(_control_config(tmp_path), transport=httpx.MockTransport(handler))
    h = _basic()
    sha = "b" * 40
    with TestClient(app) as client:
        assert client.get("/api/nodes/pi1/deploy", headers=h).json()["configured"]
        r = client.post(
            "/api/nodes/pi1/deploy/start", headers=h, json={"target_sha": sha}
        )
        assert r.status_code == 403
        r = client.post(
            "/api/nodes/pi1/deploy/start",
            headers={**h, "X-Pimon-Request": "1"},
            json={"target_sha": sha},
        )
        assert r.status_code == 200
        assert seen[-1].url.path == "/api/v1/deploy/start"
        audit = client.get("/api/audit?node=pi1&service=pimon", headers=h).json()
        assert [(e["action"], e["ok"]) for e in audit["entries"]] == [
            (f"deploy {sha[:12]}", True)
        ]


def test_os_proxy_csrf_and_audit(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/api/v1/metrics", "/api/v1/info"):
            return httpx.Response(200, json={**SNAPSHOT, "timestamp": time.time()})
        seen.append(request.url.path)
        return httpx.Response(200, json={"status": "starting"})

    app = create_app(_control_config(tmp_path), transport=httpx.MockTransport(handler))
    h = _basic()
    with TestClient(app) as client:
        client.get("/api/nodes/pi1/os", headers=h)
        assert seen[-1] == "/api/v1/os"
        assert (
            client.post("/api/nodes/pi1/os/actions/upgrade", headers=h).status_code
            == 403
        )
        r = client.post(
            "/api/nodes/pi1/os/actions/upgrade", headers={**h, "X-Pimon-Request": "1"}
        )
        assert r.status_code == 200 and seen[-1] == "/api/v1/os/actions/upgrade"
        assert (
            client.post(
                "/api/nodes/pi1/os/actions/halt", headers={**h, "X-Pimon-Request": "1"}
            ).status_code
            == 422
        )
        audit = client.get("/api/audit?node=pi1&service=os", headers=h).json()
        assert [(e["action"], e["ok"]) for e in audit["entries"]] == [("upgrade", True)]


def test_os_restart_forwards_units_and_audits(tmp_path: Path) -> None:
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/api/v1/metrics", "/api/v1/info"):
            return httpx.Response(200, json={**SNAPSHOT, "timestamp": time.time()})
        bodies.append(request.content)
        return httpx.Response(200, json={"status": "starting"})

    app = create_app(_control_config(tmp_path), transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        r = client.post(
            "/api/nodes/pi1/os/actions/restart",
            headers={**_basic(), "X-Pimon-Request": "1"},
            json={"units": ["unbound.service", "squid.service"]},
        )
        assert r.status_code == 200
        assert b'"unbound.service"' in bodies[-1]
        audit = client.get("/api/audit?node=pi1&service=os", headers=_basic()).json()
        assert audit["entries"][0]["action"] == "restart unbound, squid"


def test_stress_proxy_csrf_and_audit(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/api/v1/metrics", "/api/v1/info"):
            return httpx.Response(200, json={**SNAPSHOT, "timestamp": time.time()})
        return httpx.Response(200, json={"status": "starting"})

    app = create_app(_control_config(tmp_path), transport=httpx.MockTransport(handler))
    h = {**_basic(), "X-Pimon-Request": "1"}
    body = {"areas": ["cpu", "memory"], "burnin_s": 1800}
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/nodes/pi1/stress/start", headers=_basic(), json=body
            ).status_code
            == 403
        )
        assert (
            client.post("/api/nodes/pi1/stress/start", headers=h, json=body).status_code
            == 200
        )
        client.post("/api/nodes/pi1/stress/stop", headers=h)
        audit = client.get("/api/audit?node=pi1&service=stress", headers=_basic())
        assert [e["action"] for e in audit.json()["entries"]] == [
            "stop",
            "start cpu,memory + burn-in 30m",
        ]
