"""The hub as systemd runs it (uvicorn), behind the front door.

TestClient skips uvicorn, which by default swaps the peer address for
X-Forwarded-For on connections from 127.0.0.1: NGINX then looked like the
browser's LAN address and every signed-in request got "sign in through the
front door".
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

SECRET = "s" * 64


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_front_door_request_through_uvicorn(tmp_path: Path) -> None:
    secret = tmp_path / "proxy.secret"
    secret.write_text(SECRET + "\n")
    secret.chmod(0o640)
    port = _free_port()
    cfg = tmp_path / "hub.yaml"
    cfg.write_text(
        f"listen_host: 127.0.0.1\nlisten_port: {port}\n"
        f"database: {tmp_path / 'hub.db'}\n"
        f"proxy_auth:\n  secret_file: {secret}\n"
        "nodes: []\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "pimon.hub", "serve", "--config", str(cfg)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        url = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                httpx.get(f"{url}/healthz", timeout=1)
                break
            except httpx.TransportError:
                time.sleep(0.1)
        # What NGINX sends after Authelia said yes.
        r = httpx.get(
            f"{url}/api/me",
            headers={
                "X-Pimon-Proxy-Secret": SECRET,
                "Remote-User": "scottp",
                "Remote-Groups": "admins",
                "X-Real-IP": "192.168.1.50",
                "X-Forwarded-For": "192.168.1.50",
                "X-Forwarded-Proto": "https",
            },
            timeout=5,
        )
        assert r.status_code == 200, r.text
        me = r.json()
        assert me["user"] == "scottp" and me["role"] == "admin"
        assert me["via"] == "proxy"
        # A LAN client can't claim to be the front door by forging the header.
        r = httpx.get(
            f"{url}/api/me", headers={"X-Forwarded-For": "127.0.0.1"}, timeout=5
        )
        assert r.status_code == 403
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_responses_carry_the_dashboard_build(tmp_path: Path) -> None:
    """Open pages compare this with the build they loaded, to offer a reload."""
    from fastapi.testclient import TestClient

    from pimon.hub.app import UI_HEADER, create_app, ui_build
    from pimon.hub.config import HubConfig

    cfg = HubConfig.model_validate({"database": str(tmp_path / "hub.db"), "nodes": []})
    with TestClient(create_app(cfg)) as c:
        for path in ("/", "/app.js", "/healthz", "/api/me"):
            assert c.get(path).headers[UI_HEADER] == ui_build()
