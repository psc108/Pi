"""Stress runs kept on the hub, and new Pis assessed when they join."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from pimon.hub.app import create_app
from pimon.hub.auth import hash_password
from pimon.hub.config import HubConfig

PW = "correct horse battery"
TOKEN = "t" * 40
ADMIN = "a" * 40
CSRF = {"X-Pimon-Request": "1"}


def _cfg(tmp_path: Path, peer: str | None = "stourport") -> HubConfig:
    (tmp_path / "pi1.token").write_text(TOKEN)
    (tmp_path / "pi1.admin").write_text(ADMIN)
    return HubConfig.model_validate(
        {
            "database": str(tmp_path / "db" / "hub.db"),
            "poll_interval_s": 60,
            "auth": {"username": "admin", "password_hash": hash_password(PW)},
            **({"stress_peer": peer} if peer else {}),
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


def _basic() -> dict[str, str]:
    cred = base64.b64encode(f"admin:{PW}".encode()).decode()
    return {"Authorization": f"Basic {cred}", **CSRF}


class Agent:
    """pi1's agent: a helper that runs one stress job at a time."""

    def __init__(self) -> None:
        self.job: dict[str, Any] | None = None
        self.running = False
        self.busy: str | None = None  # e.g. an OS upgrade holding it off
        self.starts: list[dict[str, Any]] = []

    def finish(self, status: str = "passed") -> None:
        assert self.job is not None
        self.running = False
        self.job.update(
            status=status,
            phase="done",
            finished=self.job["started"] + 3000,
            rated={"model": "Raspberry Pi 4 Model B Rev 1.4", "cores": 4},
            results={"cpu": {"status": "pass"}, "memory": {"status": "fail"}},
        )

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v1/metrics":
                return httpx.Response(200, json={"timestamp": time.time()})
            if path == "/api/v1/info":
                return httpx.Response(
                    200, json={"serial": "10000000abcdef01", "model": "Pi 4"}
                )
            if path == "/api/v1/stress":
                return httpx.Response(
                    200,
                    json={
                        "configured": True,
                        "running": self.running,
                        "defaults": {"peer": None},
                        "job": self.job,
                        "log": "[12:00:00] result: done\n",
                    },
                )
            if path == "/api/v1/stress/start":
                if self.busy:
                    return httpx.Response(409, json={"detail": {"message": self.busy}})
                body = json.loads(request.content)
                self.starts.append(body)
                self.job = {**body, "status": "starting", "started": 1.7e9}
                self.running = True
                return httpx.Response(200, json=self.job)
            return httpx.Response(404)

        return httpx.MockTransport(handler)


def test_runs_are_kept_with_the_board_serial(tmp_path: Path) -> None:
    agent = Agent()
    app = create_app(_cfg(tmp_path), transport=agent.transport())
    with TestClient(app) as c:
        h = _basic()
        r = c.post("/api/nodes/pi1/stress/start", json={"areas": ["cpu"]}, headers=h)
        assert r.status_code == 200
        agent.finish("failed")
        # Seeing the finished run (here via the dashboard's poll) records it once.
        c.get("/api/nodes/pi1/stress", headers=h)
        c.get("/api/nodes/pi1/stress", headers=h)
        runs = c.get("/api/nodes/pi1/assessments", headers=h).json()["runs"]
        assert len(runs) == 1
        run = runs[0]
        assert run["serial"] == "10000000abcdef01"
        assert run["model"] == "Raspberry Pi 4 Model B Rev 1.4"
        assert run["trigger"] == "manual" and run["status"] == "failed"
        assert run["results"] == {"cpu": "pass", "memory": "fail"}
        full = c.get(f"/api/nodes/pi1/assessments/{run['id']}", headers=h).json()
        assert full["job"]["rated"]["cores"] == 4 and "result: done" in full["log"]
        latest = c.get("/api/assessments", headers=h).json()["nodes"]["pi1"]
        assert latest["latest"]["id"] == run["id"] and latest["queued"] is None
    # Still there after a hub restart.
    with TestClient(create_app(_cfg(tmp_path), transport=agent.transport())) as c:
        assert (
            len(c.get("/api/nodes/pi1/assessments", headers=_basic()).json()["runs"])
            == 1
        )


def test_a_queued_assessment_waits_for_the_node_then_runs_everything(
    tmp_path: Path,
) -> None:
    agent = Agent()
    agent.busy = "an OS update job is running"
    app = create_app(_cfg(tmp_path), transport=agent.transport())
    tick = app.state.assessments.tick
    with TestClient(app) as c:
        h = _basic()
        assert c.post("/api/nodes/pi1/assessments", headers=h).status_code == 200
        c.portal.call(tick)
        q = c.get("/api/assessments", headers=h).json()["nodes"]["pi1"]["queued"]
        assert q["started"] is None and q["attempts"] >= 1
        assert "OS update" in q["last_error"]

        agent.busy = None
        c.portal.call(tick)
        assert agent.starts[-1] == {
            "areas": ["cpu", "memory", "storage", "network"],
            "peer": "stourport",  # the hub's stress_peer: pi1 has none
        }
        c.portal.call(tick)  # still running: nothing recorded, nothing restarted
        assert len(agent.starts) == 1
        assert c.get("/api/nodes/pi1/assessments", headers=h).json()["runs"] == []

        agent.finish()
        c.portal.call(tick)
        body = c.get("/api/nodes/pi1/assessments", headers=h).json()
        assert body["queued"] is None
        assert [r["trigger"] for r in body["runs"]] == ["requested from the dashboard"]
        audit = c.get("/api/audit", headers=h).json()["entries"]
        assert any(e["action"].startswith("assessment start") for e in audit)


def test_without_a_peer_the_network_is_left_out(tmp_path: Path) -> None:
    agent = Agent()
    app = create_app(_cfg(tmp_path, peer=None), transport=agent.transport())
    with TestClient(app) as c:
        c.post("/api/nodes/pi1/assessments", headers=_basic())
        c.portal.call(app.state.assessments.tick)
        assert agent.starts == [{"areas": ["cpu", "memory", "storage"]}]


def test_queueing_needs_admin_and_can_be_cancelled(tmp_path: Path) -> None:
    app = create_app(_cfg(tmp_path), transport=Agent().transport())
    with TestClient(app) as c:
        assert c.post("/api/nodes/pi1/assessments").status_code == 401
        assert (
            c.post("/api/nodes/nope/assessments", headers=_basic()).status_code == 404
        )
        c.post("/api/nodes/pi1/assessments", headers=_basic())
        r = c.delete("/api/nodes/pi1/assessments/queued", headers=_basic())
        assert r.status_code == 200
        r = c.delete("/api/nodes/pi1/assessments/queued", headers=_basic())
        assert r.status_code == 404
