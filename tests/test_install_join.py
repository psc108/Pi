"""install.sh --join: the request a new Pi sends to the hub."""

from __future__ import annotations

import hashlib
import json
import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

INSTALL_SH = Path(__file__).resolve().parents[1] / "deploy" / "install.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _fake_hub(status: int, reply: dict[str, Any]) -> tuple[HTTPServer, list[dict]]:
    got: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server API
            n = int(self.headers["Content-Length"])
            got.append({"path": self.path, "body": json.loads(self.rfile.read(n))})
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, got


def _run_join(
    tmp_path: Path, hub_url: str, agent_port: int
) -> subprocess.CompletedProcess:
    conf = tmp_path / "etc"
    conf.mkdir(exist_ok=True)
    (conf / "agent.token").write_text("t" * 64 + "\n")
    (conf / "agent-admin.token").write_text("a" * 64 + "\n")
    (conf / "agent.yaml").write_text(f"listen_port: {agent_port}\n")
    script = f"""
source "{INSTALL_SH}"
CONF_DIR="{conf}"; ROLE=agent
JOIN_URL="{hub_url}"; JOIN_CODE=pmj-abcdefghijkl; JOIN_NAME=pi-new
join_hub
"""
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True)


@pytest.fixture
def agent_port() -> Any:
    """Something listening where the agent would be."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    yield sock.getsockname()[1]
    sock.close()


def test_join_sends_code_name_and_tokens(tmp_path: Path, agent_port: int) -> None:
    reply = {"name": "pi-new", "url": "http://10.0.0.9:9101", "group": "group 2",
             "control": True, "rejoined": False}  # fmt: skip
    server, got = _fake_hub(200, reply)
    try:
        proc = _run_join(tmp_path, f"http://127.0.0.1:{server.server_port}", agent_port)
    finally:
        server.shutdown()
    assert proc.returncode == 0, proc.stderr
    assert got[0]["path"] == "/api/join"
    assert got[0]["body"] == {
        "code": "pmj-abcdefghijkl", "name": "pi-new", "port": agent_port,
        "scheme": "http", "token": "t" * 64, "admin_token": "a" * 64,
    }  # fmt: skip
    assert "joined the hub as 'pi-new' in group 'group 2'" in proc.stderr
    # The tokens travel in the request body only, never on a command line.
    assert "t" * 64 not in proc.stderr


def test_join_reports_the_hubs_reason(tmp_path: Path, agent_port: int) -> None:
    server, _ = _fake_hub(
        403, {"detail": "join code is not valid (wrong, used or expired)"}
    )
    try:
        proc = _run_join(tmp_path, f"http://127.0.0.1:{server.server_port}", agent_port)
    finally:
        server.shutdown()
    assert proc.returncode == 1
    assert "refused the join (HTTP 403): join code is not valid" in proc.stderr


def _ca_server(pem: str) -> HTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            data = pem.encode()
            self.send_response(200 if self.path == "/ca.crt" else 404)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_the_cluster_ca_is_trusted_only_with_the_right_fingerprint(
    tmp_path: Path,
) -> None:
    """Behind the front door the join URL is https with the cluster's own CA:
    install.sh fetches it over http, so the pinned fingerprint is what counts."""
    key, crt = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
         "ec_paramgen_curve:P-256", "-nodes", "-keyout", str(key), "-out", str(crt),
         "-days", "1", "-subj", "/CN=test root"],
        check=True, capture_output=True,
    )  # fmt: skip
    der = subprocess.run(
        ["openssl", "x509", "-in", str(crt), "-outform", "DER"],
        check=True,
        capture_output=True,
    ).stdout
    good = hashlib.sha256(der).hexdigest()
    server = _ca_server(crt.read_text())
    url = f"http://127.0.0.1:{server.server_port}/ca.crt"
    try:
        for fp, ok in ((good, True), ("0" * 64, False)):
            dest = tmp_path / f"out-{ok}.crt"
            proc = subprocess.run(
                ["bash", "-c", f'source "{INSTALL_SH}"; fetch_cluster_ca "$@"', "x",
                 url, fp, str(dest)],
                capture_output=True, text=True,
            )  # fmt: skip
            assert (proc.returncode == 0) is ok, proc.stderr
            assert dest.exists() is ok
            if not ok:
                assert "refusing it" in proc.stderr
    finally:
        server.shutdown()
    assert "BEGIN CERTIFICATE" in (tmp_path / "out-True.crt").read_text()


def test_ca_fingerprint_needs_https(tmp_path: Path) -> None:
    proc = subprocess.run(
        [str(INSTALL_SH), "--join", "http://hub:8080", "--code", "pmj-abcdefghijkl",
         "--ca-fingerprint", "ab" * 32, "--dry-run"],
        capture_output=True, text=True,
    )  # fmt: skip
    assert proc.returncode == 64 and "goes with an https://" in proc.stderr
