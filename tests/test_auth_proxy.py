"""Sign-in through the front door (NGINX + Authelia) and per-role permissions."""

from __future__ import annotations

import base64
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pimon.hub.app import create_app
from pimon.hub.auth import required_role, role_from_groups
from pimon.hub.config import HubConfig

PW = "correct horse battery"
SECRET = "s" * 48
TOKEN = "t" * 40
ADMIN = "a" * 40
CSRF = {"X-Pimon-Request": "1"}
FRONT_DOOR = ("127.0.0.1", 40000)
LAN = ("192.168.1.50", 40000)


def _cfg(tmp_path: Path) -> HubConfig:
    from pimon.hub.auth import hash_password

    (tmp_path / "pi1.token").write_text(TOKEN)
    (tmp_path / "pi1.admin").write_text(ADMIN)
    (tmp_path / "proxy.secret").write_text(SECRET)
    (tmp_path / "proxy.secret").chmod(0o600)
    return HubConfig.model_validate(
        {
            "database": str(tmp_path / "db" / "hub.db"),
            "poll_interval_s": 60,
            "auth": {"username": "admin", "password_hash": hash_password(PW)},
            "proxy_auth": {"secret_file": str(tmp_path / "proxy.secret")},
            "nodes": [
                {
                    "name": "pi1",
                    "url": "http://pi1:9101",
                    "token_file": str(tmp_path / "pi1.token"),
                    "admin_token_file": str(tmp_path / "pi1.admin"),
                }
            ],
        }
    )


def _agent(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/api/v1/metrics", "/api/v1/info"):
            return httpx.Response(200, json={"timestamp": time.time()})
        seen.append(request)
        if request.url.path == "/api/v1/os":
            return httpx.Response(200, json={"configured": True})
        if request.url.path.endswith("/actions/restart"):
            return httpx.Response(200, json={"action": "restart", "output": ""})
        if request.url.path == "/api/v1/deploy/start":
            return httpx.Response(200, json={"status": "starting"})
        return httpx.Response(404, json={"detail": "Not Found"})

    return httpx.MockTransport(handler)


def _as(user: str, groups: str, secret: str = SECRET) -> dict[str, str]:
    return {
        "X-Pimon-Proxy-Secret": secret,
        "Remote-User": user,
        "Remote-Groups": groups,
        **CSRF,
    }


def _app(tmp_path: Path):
    seen: list[httpx.Request] = []
    application = create_app(_cfg(tmp_path), transport=_agent(seen))
    application.state.seen = seen
    return application


@pytest.fixture
def app(tmp_path: Path):
    return _app(tmp_path)


def test_roles_from_groups_and_routes() -> None:
    m = {"admins": "admin", "operators": "operator", "viewers": "viewer"}
    assert role_from_groups(["viewers", "Admins"], m) == "admin"
    assert role_from_groups(["operators"], m) == "operator"
    assert role_from_groups(["family", ""], m) == "viewer"
    assert required_role("GET", "/api/cluster") == "viewer"
    assert required_role("POST", "/api/nodes/pi1/services/unbound/actions/x") == (
        "operator"
    )
    assert required_role("PUT", "/api/nodes/pi1/services/unbound/files/records") == (
        "operator"
    )
    for path in ("/api/nodes/pi1/deploy/start", "/api/nodes/pi1/os/actions/reboot",
                 "/api/nodes/pi1/stress/start", "/api/cluster/join-codes",
                 "/api/anything-new"):  # fmt: skip
        assert required_role("POST", path) == "admin"
    # A pcap holds real traffic: downloading one is admin even as a GET, while
    # the capture status read stays viewer.
    assert required_role("GET", "/api/nodes/pi1/capture/files/cap-x.pcap") == "admin"
    assert required_role("GET", "/api/nodes/pi1/capture") == "viewer"
    # The live Kismet map lists device addresses: admin even as a GET, while the
    # Kismet status read stays viewer.
    assert required_role("GET", "/api/nodes/pi1/kismet/graph") == "admin"
    assert required_role("GET", "/api/nodes/pi1/kismet") == "viewer"


def test_viewer_operator_admin(app) -> None:
    restart = "/api/nodes/pi1/services/unbound/actions/restart"
    deploy = "/api/nodes/pi1/deploy/start"
    body = {"target_sha": "b" * 40}
    with TestClient(app, client=FRONT_DOOR) as c:
        me = c.get("/api/me", headers=_as("alice", "viewers")).json()
        assert me == {"user": "alice", "role": "viewer", "via": "proxy",
                      "login_configured": True}  # fmt: skip
        assert c.get("/api/nodes", headers=_as("alice", "viewers")).status_code == 200
        r = c.post(restart, headers=_as("alice", "viewers"), json={})
        assert r.status_code == 403 and "needs the operator role" in r.json()["detail"]

        assert (
            c.post(restart, headers=_as("bob", "operators"), json={}).status_code == 200
        )
        r = c.post(deploy, headers=_as("bob", "operators"), json=body)
        assert r.status_code == 403 and "needs the admin role" in r.json()["detail"]

        r = c.post(deploy, headers=_as("carol", "admins,viewers"), json=body)
        assert r.status_code == 200
        audit = c.get("/api/audit", headers=_as("carol", "admins")).json()["entries"]
        assert [(e["user"], e["action"]) for e in audit[:2]] == [
            ("carol", f"deploy {'b' * 12}"),
            ("bob", "restart"),
        ]
    # Only the operator's restart and the admin's deploy reached the agent.
    assert [q.url.path for q in app.state.seen] == [
        "/api/v1/services/unbound/actions/restart",
        "/api/v1/deploy/start",
    ]


def test_identity_headers_need_secret_and_trusted_address(app, tmp_path: Path) -> None:
    with TestClient(app, client=FRONT_DOOR) as c:
        r = c.get("/api/me", headers=_as("mallory", "admins", secret="x" * 48))
        # Wrong secret: not the front door; a local request needs the password.
        assert r.status_code == 401
        r = c.get("/api/me", headers={**_as("x", "admins"), "Remote-User": ""})
        assert r.status_code == 403 and "no signed-in user" in r.json()["detail"]
    with TestClient(_app(tmp_path), client=LAN) as c:
        # Right secret, but not from the front door's address.
        r = c.get("/api/me", headers=_as("mallory", "admins"))
        assert r.status_code == 403 and "front door" in r.json()["detail"]
        # The password login is local-only once there is a front door: no prompt.
        cred = base64.b64encode(f"admin:{PW}".encode()).decode()
        r = c.get("/api/nodes", headers={"Authorization": f"Basic {cred}"})
        assert r.status_code == 403 and "WWW-Authenticate" not in r.headers
        assert c.get("/healthz").status_code == 200


def test_local_password_login_is_the_way_in_when_the_front_door_is_down(app) -> None:
    cred = base64.b64encode(f"admin:{PW}".encode()).decode()
    with TestClient(app, client=FRONT_DOOR) as c:
        assert c.get("/api/nodes").status_code == 401
        me = c.get("/api/me", headers={"Authorization": f"Basic {cred}"}).json()
        assert me["role"] == "admin" and me["via"] == "local"


def test_join_through_the_front_door_uses_the_real_client(app, tmp_path: Path) -> None:
    with TestClient(app, client=FRONT_DOOR) as c:
        code = c.post(
            "/api/cluster/join-codes", json={}, headers=_as("carol", "admins")
        ).json()["code"]
        # Authelia bypasses /api/join; NGINX still adds the secret and X-Real-IP.
        r = c.post(
            "/api/join",
            headers={"X-Pimon-Proxy-Secret": SECRET, "X-Real-IP": "192.168.1.77"},
            json={"code": code, "name": "pi-new", "token": TOKEN, "admin_token": ADMIN},
        )
        assert r.status_code == 200, r.text
        assert r.json()["url"] == "http://192.168.1.77:9101"
    with TestClient(_app(tmp_path), client=LAN) as c:
        # A direct caller can't claim an address with X-Real-IP.
        code = "pmj-" + "z" * 20
        r = c.post(
            "/api/join",
            headers={"X-Real-IP": "10.9.9.9"},
            json={"code": code, "name": "pi-x", "token": TOKEN},
        )
        assert r.status_code == 403


def test_join_command_behind_the_front_door_pins_the_ca(tmp_path: Path) -> None:
    """NGINX talks http to the hub, but a new Pi must join over https on the
    public name, trusting the cluster CA by its fingerprint."""
    import hashlib
    import ssl
    import subprocess

    key, crt = tmp_path / "ca.key", tmp_path / "ca.crt"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
         "ec_paramgen_curve:P-256", "-nodes", "-keyout", str(key), "-out", str(crt),
         "-days", "1", "-subj", "/CN=test root"],
        check=True, capture_output=True,
    )  # fmt: skip
    cfg = _cfg(tmp_path).model_copy(update={"ca_file": crt})
    fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(crt.read_text())).hexdigest()
    with TestClient(create_app(cfg, transport=_agent([])), client=FRONT_DOOR) as c:
        r = c.post(
            "/api/cluster/join-codes",
            json={},
            headers={**_as("carol", "admins"), "Host": "pimon.pi.home.arpa"},
        )
        cmd = r.json()["command"]
        assert cmd.startswith(
            "sudo ./deploy/install.sh --join https://pimon.pi.home.arpa "
        )
        assert cmd.endswith(f" --ca-fingerprint {fp}")
        # The local password login (ssh tunnel) keeps the address it used.
        cred = base64.b64encode(f"admin:{PW}".encode()).decode()
        r = c.post(
            "/api/cluster/join-codes",
            json={},
            headers={"Authorization": f"Basic {cred}", **CSRF},
        )
        assert "--join http://testserver --code" in r.json()["command"]
        assert "--ca-fingerprint" not in r.json()["command"]
