"""Groups, join codes and joining Pis (hub side)."""

from __future__ import annotations

import base64
import stat
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from pimon.hub.app import create_app
from pimon.hub.auth import hash_password
from pimon.hub.config import HubConfig

PW = "correct horse battery"
TOKEN = "t" * 40
ADMIN = "a" * 40
NEW_TOKEN = "n" * 40
NEW_ADMIN = "m" * 40
CSRF = {"X-Pimon-Request": "1"}


def _cfg(tmp_path: Path, auth: bool = True) -> HubConfig:
    (tmp_path / "pi1.token").write_text(TOKEN)
    extra: dict = {}
    if auth:
        extra["auth"] = {"username": "admin", "password_hash": hash_password(PW)}
    return HubConfig.model_validate(
        {
            "database": str(tmp_path / "db" / "hub.db"),
            "poll_interval_s": 60,
            "nodes": [
                {
                    "name": "pi1",
                    "url": "http://pi1:9101",
                    "token_file": str(tmp_path / "pi1.token"),
                }
            ],
            **extra,
        }
    )


def _basic() -> dict[str, str]:
    cred = base64.b64encode(f"admin:{PW}".encode()).decode()
    return {"Authorization": f"Basic {cred}", **CSRF}


def _transport(seen: list[httpx.Request], admin_ok: bool = True) -> httpx.MockTransport:
    """Agents: pi1 (hub.yaml) and whatever joins, reached at 'testclient'."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        auth = request.headers.get("authorization", "")
        if request.url.path in ("/api/v1/metrics", "/api/v1/info"):
            if auth in (f"Bearer {TOKEN}", f"Bearer {NEW_TOKEN}"):
                return httpx.Response(200, json={"timestamp": time.time()})
            return httpx.Response(401)
        if request.url.path == "/api/v1/os":
            if admin_ok and auth == f"Bearer {NEW_ADMIN}":
                return httpx.Response(200, json={"configured": True})
            return httpx.Response(401)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _join(client: TestClient, code: str, name: str = "pi-new", **kw: object):
    body = {"code": code, "name": name, "token": NEW_TOKEN, "admin_token": NEW_ADMIN}
    return client.post("/api/join", json={**body, **kw})


def test_groups_need_login_and_csrf(tmp_path: Path) -> None:
    app = create_app(_cfg(tmp_path), transport=_transport([]))
    with TestClient(app) as c:
        r = c.post("/api/cluster/groups", json={"name": "g1"})
        assert r.status_code == 401
        auth_only = {"Authorization": _basic()["Authorization"]}
        r = c.post("/api/cluster/groups", json={"name": "g1"}, headers=auth_only)
        assert r.status_code == 403
        for name in ("group 1", "group 2"):
            r = c.post("/api/cluster/groups", json={"name": name}, headers=_basic())
            assert r.status_code == 200, r.text
        r = c.post("/api/cluster/groups", json={"name": "group 1"}, headers=_basic())
        assert r.status_code == 409
        r = c.post("/api/cluster/groups", json={"name": "../x"}, headers=_basic())
        assert r.status_code == 422

        r = c.put("/api/cluster/nodes/pi1/group", json={"group": "group 2"},
                  headers=_basic())  # fmt: skip
        assert r.status_code == 200
        nodes = c.get("/api/nodes", headers=_basic()).json()
        assert nodes["groups"] == ["group 1", "group 2"]
        assert nodes["nodes"][0]["group"] == "group 2"

        r = c.put("/api/cluster/groups", json={"names": ["group 2", "group 1"]},
                  headers=_basic())  # fmt: skip
        assert r.json()["groups"] == ["group 2", "group 1"]
        r = c.put("/api/cluster/groups", json={"names": ["group 2"]}, headers=_basic())
        assert r.status_code == 422

        r = c.delete("/api/cluster/groups/group 2", headers=_basic())
        assert r.status_code == 200
        ov = c.get("/api/cluster", headers=_basic()).json()
        assert ov["groups"] == ["group 1"]
        assert ov["nodes"][0] == {
            "name": "pi1", "group": None, "source": "hub.yaml", "online": True,
            "url": "http://pi1:9101", "control": False,
        }  # fmt: skip
        audit = c.get("/api/audit?service=cluster", headers=_basic()).json()
        assert "add group group 1" in [e["action"] for e in audit["entries"]]


def test_join_with_a_code_adds_the_pi_to_its_group(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    cfg = _cfg(tmp_path)
    app = create_app(cfg, transport=_transport(seen))
    with TestClient(app) as c:
        c.post("/api/cluster/groups", json={"name": "group 1"}, headers=_basic())
        r = c.post(
            "/api/cluster/join-codes",
            json={"group": "group 1", "uses": 2, "ttl_hours": 1},
            headers=_basic(),
        )
        code = r.json()["code"]
        assert (
            code.startswith("pmj-")
            and "--join http://testserver" in r.json()["command"]
        )
        listed = c.get("/api/cluster", headers=_basic()).json()["codes"]
        assert listed[0]["uses_left"] == 2 and "code" not in listed[0]

        r = _join(c, code)  # no Basic auth: the code is the credential
        assert r.status_code == 200, r.text
        assert r.json() == {
            "name": "pi-new", "url": "http://testclient:9101", "group": "group 1",
            "control": True, "rejoined": False, "assessment_queued": True,
        }  # fmt: skip
        # Queued for a stress-test assessment, run once the Pi is up and idle.
        queued = c.get("/api/assessments", headers=_basic()).json()["nodes"]
        assert queued["pi-new"]["queued"]["reason"] == "joined the cluster"
        assert queued["pi1"]["queued"] is None
        # The hub checked both tokens against the agent before accepting.
        probes = [q for q in seen if q.url.host == "testclient"]
        assert [q.url.path for q in probes][:2] == ["/api/v1/info", "/api/v1/os"]

        tokens = cfg.database.parent / "nodes"
        tok = tokens / "pi-new.token"
        assert tok.read_text().strip() == NEW_TOKEN
        assert stat.S_IMODE(tok.stat().st_mode) == 0o600
        assert (tokens / "pi-new.admin.token").read_text().strip() == NEW_ADMIN

        nodes = c.get("/api/nodes", headers=_basic()).json()["nodes"]
        new = next(n for n in nodes if n["name"] == "pi-new")
        assert new["group"] == "group 1" and new["control"] is True

        assert _join(c, code, "pi-two").status_code == 200
        r = _join(c, code, "pi-three")  # two uses only
        assert r.status_code == 403 and "not valid" in r.json()["detail"]

    # Joined Pis survive a hub restart.
    with TestClient(create_app(cfg, transport=_transport([]))) as c:
        names = [
            n["name"] for n in c.get("/api/nodes", headers=_basic()).json()["nodes"]
        ]
        assert names == ["pi1", "pi-new", "pi-two"]


def test_join_refusals_do_not_use_up_the_code(tmp_path: Path) -> None:
    app = create_app(_cfg(tmp_path), transport=_transport([], admin_ok=False))
    with TestClient(app) as c:
        code = c.post("/api/cluster/join-codes", json={}, headers=_basic()).json()[
            "code"
        ]
        assert _join(c, "pmj-wrong-code").status_code == 403
        r = _join(c, code, "pi1")
        assert r.status_code == 409 and "hub.yaml" in r.json()["detail"]
        r = _join(c, code, "bad name!")
        assert r.status_code == 422
        r = _join(c, code)  # admin token rejected by the agent
        assert r.status_code == 422 and "control API" in r.json()["detail"]
        r = _join(c, code, token="x" * 40)
        assert r.status_code == 422 and "rejected its token" in r.json()["detail"]
        assert c.get("/api/cluster", headers=_basic()).json()["codes"][0]["used"] == 0
        r = _join(c, code, admin_token=None)  # read-only Pi is still fine
        assert r.status_code == 200 and r.json()["control"] is False
        audit = c.get("/api/audit?service=cluster", headers=_basic()).json()["entries"]
        assert sum(1 for e in audit if e["action"] == "join" and not e["ok"]) == 5


def test_join_is_rate_limited(tmp_path: Path) -> None:
    app = create_app(_cfg(tmp_path), transport=_transport([]))
    with TestClient(app) as c:
        for _ in range(10):
            assert _join(c, "pmj-guess-guess").status_code == 403
        assert _join(c, "pmj-guess-guess").status_code == 429


def test_no_joins_without_dashboard_login(tmp_path: Path) -> None:
    app = create_app(_cfg(tmp_path, auth=False), transport=_transport([]))
    with TestClient(app) as c:
        r = c.post("/api/cluster/join-codes", json={}, headers=CSRF)
        assert r.status_code == 403 and "auth" in r.json()["detail"]
        assert _join(c, "pmj-anything-x").status_code == 403


def test_remove_joined_node_but_not_static(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    app = create_app(cfg, transport=_transport([]))
    with TestClient(app) as c:
        code = c.post("/api/cluster/join-codes", json={}, headers=_basic()).json()[
            "code"
        ]
        assert _join(c, code).status_code == 200
        r = c.delete("/api/cluster/nodes/pi1", headers=_basic())
        assert r.status_code == 409
        r = c.delete("/api/cluster/nodes/pi-new", headers=_basic())
        assert r.status_code == 200
        names = [
            n["name"] for n in c.get("/api/nodes", headers=_basic()).json()["nodes"]
        ]
        assert names == ["pi1"]
        assert not (cfg.database.parent / "nodes" / "pi-new.token").exists()


def test_revoked_code_cannot_be_used(tmp_path: Path) -> None:
    app = create_app(_cfg(tmp_path), transport=_transport([]))
    with TestClient(app) as c:
        out = c.post("/api/cluster/join-codes", json={}, headers=_basic()).json()
        c.delete(f"/api/cluster/join-codes/{out['id']}", headers=_basic())
        assert _join(c, out["code"]).status_code == 403
        assert c.get("/api/cluster", headers=_basic()).json()["codes"] == []
