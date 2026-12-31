"""The Map item: the map service, its agent relay, and moving it between Pis."""

from __future__ import annotations

import base64
import hashlib
import io
import sqlite3
import subprocess
import time
import urllib.error
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pimon.agent.app import create_app as create_agent
from pimon.helper.config import MapMoveConfig
from pimon.helper.mapmove import MapMoveController
from pimon.helper.protocol import HelperError
from pimon.hub import maphost
from pimon.hub.app import create_app as create_hub
from pimon.hub.auth import hash_password, required_role
from pimon.hub.config import HubConfig
from pimon.mapsvc import handover_name_ok
from pimon.mapsvc.app import create_map_app

PW = "correct horse battery"
ZIM = "maps_en_united-kingdom_2026-06.zim"
ZIM_BYTES = b"ZIM\x04" + bytes(range(256)) * 300
MARKER = {"lat": 51.5, "lon": -0.12, "label": "Camp", "note": ""}


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ------------------------------------------------------------ the map service


def _wait(c: TestClient, want: str = "ready") -> dict[str, Any]:
    for _ in range(200):
        st = c.get("/handover").json()
        if st["status"] != "preparing":
            break
        time.sleep(0.02)
    assert st["status"] == want, st
    return st


def test_names() -> None:
    assert handover_name_ok("db", "markers.db")
    assert not handover_name_ok("db", "hub.db")
    assert handover_name_ok("zim", ZIM)
    assert not handover_name_ok("zim", "wikipedia_en_all_2026-05.zim")
    assert not handover_name_ok("zim", "../maps_x.zim")
    assert not handover_name_ok("etc", "markers.db")


def test_handover_snapshots_checks_and_freezes(tmp_path: Path) -> None:
    lib = tmp_path / "kiwix"
    lib.mkdir()
    (lib / ZIM).write_bytes(ZIM_BYTES)
    (tmp_path / "data").mkdir()
    with TestClient(create_map_app(tmp_path / "data")) as c:
        assert c.post("/markers", json=MARKER, headers={"X-Pimon-User": "ann"}).json()
        r = c.post(
            "/handover", json={"target": "pi2", "zim_dir": str(lib), "zims": [ZIM]}
        )
        assert r.status_code == 200
        st = _wait(c)
        files = {(f["kind"], f["name"]): f for f in st["files"]}
        # Only the databases that exist, and the ZIM where it lies.
        assert set(files) == {("db", "markers.db"), ("zim", ZIM)}
        assert files[("zim", ZIM)]["sha256"] == _sha(ZIM_BYTES)
        got = c.get("/handover/files/db/markers.db").content
        assert _sha(got) == files[("db", "markers.db")]["sha256"]
        assert c.get(f"/handover/files/zim/{ZIM}").content == ZIM_BYTES
        part = c.get(f"/handover/files/zim/{ZIM}", headers={"Range": "bytes=10-"})
        assert part.status_code == 206 and part.content == ZIM_BYTES[10:]
        # Nothing outside the snapshot.
        assert c.get("/handover/files/db/postcodes.db").status_code == 404
        assert c.get("/handover/files/db/..%2Fmarkers.db").status_code == 404
        # Changes wait, so the copy can't leave any behind.
        r = c.post("/markers", json=MARKER)
        assert r.status_code == 409 and "pi2" in r.json()["detail"]
        assert c.post("/postcodes/update").status_code == 409
        assert c.delete("/handover").json() == {"status": "idle"}
        assert c.post("/markers", json=MARKER).status_code == 200
        assert c.get("/handover/files/db/markers.db").status_code == 404
        assert c.get("/status").json()["markers"] == 2


def test_handover_refuses_what_is_not_a_map(tmp_path: Path) -> None:
    with TestClient(create_map_app(tmp_path)) as c:
        for zims in (["wikipedia_en_all_2026-05.zim"], ["../maps_x.zim"]):
            body = {"target": "x", "zim_dir": "/srv/kiwix", "zims": zims}
            assert c.post("/handover", json=body).status_code == 422
        body = {"target": "x", "zim_dir": str(tmp_path), "zims": [ZIM]}
        assert c.post("/handover", json=body).status_code == 404


# ------------------------------------------------------------ the agent


class Helper:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def call(self, request: dict[str, Any]) -> Any:
        self.requests.append(request)
        if request["op"] == "mapmove_start":
            raise HelperError("conflict", "install the Map item on this Pi first")
        return {"ok": True}


def _agent(tmp_path: Path, transport: Any = None) -> tuple[TestClient, Helper]:
    class Sampler:
        info: dict[str, Any] = {}

        def snapshot(self) -> dict[str, Any]:
            return {}

    helper = Helper()
    app = create_agent(
        Sampler(),
        "t" * 40,
        manage_sampler=False,
        admin_token="a" * 40,  # type: ignore[arg-type]
        helper=helper,
        map_socket=tmp_path / "none.sock",
        map_transport=transport,
    )
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer " + "a" * 40
    return c, helper


def test_agent_relays_to_the_map_service(tmp_path: Path) -> None:
    map_app = create_map_app(tmp_path)
    c, _ = _agent(tmp_path, httpx.ASGITransport(app=map_app))
    with c:
        r = c.post("/api/v1/map/markers", json=MARKER, headers={"X-Pimon-User": "bob"})
        assert r.status_code == 200
        [m] = c.get("/api/v1/map/markers").json()["markers"]
        assert m["created_by"] == "bob"
        # Errors always come back as {code, message}, which the hub reads.
        r = c.get("/api/v1/map/mesh/node/lw:a%2Fb%2Fc")
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "map"
        assert "LoRa networks" in r.json()["detail"]["message"]
        r = c.get("/api/v1/map/roadside/within?kinds=x&s=0&w=0&n=1&e=1")
        assert r.status_code == 422 and r.json()["detail"]["code"] == "map"
        # Ranges pass both ways, so a stopped copy resumes.
        c.post("/api/v1/map/handover", json={"target": "pi2"})
        for _ in range(100):
            if c.get("/api/v1/map/handover").json()["status"] == "ready":
                break
            time.sleep(0.02)
        r = c.get(
            "/api/v1/map/handover/files/db/markers.db", headers={"Range": "bytes=0-15"}
        )
        assert r.status_code == 206 and r.content == b"SQLite format 3\x00"
        assert r.headers["content-range"].startswith("bytes 0-15/")
        c.delete("/api/v1/map/handover")
        for bad in ("/api/v1/map/.hidden", "/api/v1/map/a/%2e%2e/b"):
            assert c.get(bad).status_code == 404, bad
        assert (
            c.get("/api/v1/map/markers", headers={"Authorization": ""}).status_code
            == 401
        )


def test_agent_without_the_map_service(tmp_path: Path) -> None:
    c, _ = _agent(tmp_path)
    with c:
        r = c.get("/api/v1/map/markers")
        assert r.status_code == 503 and r.json()["detail"]["code"] == "map_down"


def test_agent_points_the_helper_at_the_hub(tmp_path: Path) -> None:
    c, helper = _agent(tmp_path)
    body = {
        "port": 8080,
        "ticket": "k" * 43,
        "source": "pi1",
        "files": [{"kind": "zim", "name": ZIM, "size": 3, "sha256": "0" * 64}],
    }
    with c:
        assert c.post("/api/v1/mapmove/start", json=body).status_code == 409
        req = helper.requests[-1]
        assert req["url"] == "http://testclient:8080/api/maps/handover/blob"
        bad = {**body, "files": [{**body["files"][0], "name": "wiki_en_all.zim"}]}
        assert c.post("/api/v1/mapmove/start", json=bad).status_code == 422


# ------------------------------------------------------------ the new Pi's helper


class Resp(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200) -> None:
        super().__init__(data)
        self.status = status

    def __enter__(self) -> Resp:
        return self

    def __exit__(self, *a: object) -> None:
        self.close()


class Node:
    """systemctl, kiwix-manage and the hub, as the helper's job sees them."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.calls: list[list[str]] = []
        self.fail_once: set[str] = set()
        self.active: set[str] = set()

    def run(self, cmd: Any, timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(cmd))
        out = ""
        if cmd[:2] == ["systemctl", "is-active"]:
            out = "active" if cmd[2] in self.active else "inactive"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def open(self, req: Any, timeout: float) -> Resp:
        assert req.get_header("X-pimon-map-ticket") == "k" * 43
        name = req.full_url.rsplit("/", 1)[1]
        data = self.files[name]
        if name in self.fail_once:
            self.fail_once.discard(name)
            return Resp(data[: len(data) // 2])  # the connection drops halfway
        rng = req.get_header("Range")
        if rng:
            start = int(rng.split("=")[1].rstrip("-"))
            return Resp(data[start:], 206)
        return Resp(data)


def _mover(
    tmp_path: Path, node: Node, map_installed: bool = True, kiwix: bool = True
) -> tuple[MapMoveController, Path, Path]:
    data = tmp_path / "pimon-map"
    lib = tmp_path / "kiwix"
    data.mkdir(parents=True)
    lib.mkdir()
    cfg = MapMoveConfig(state_dir=tmp_path / "state", data_dir=data)
    ctl = MapMoveController(
        cfg,
        node.run,
        (lambda: lib) if kiwix else (lambda: None),
        lambda: map_installed,
        opener=node.open,
        sleep=lambda s: None,
        chown=lambda p: None,
    )
    return ctl, data, lib


def _request(files: dict[str, bytes], zims: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "url": "http://192.168.1.182:8080/api/maps/handover/blob",
        "ticket": "k" * 43,
        "source": "pi1",
        "files": [
            {
                "kind": "zim" if n in zims else "db",
                "name": n,
                "size": len(b),
                "sha256": _sha(b),
            }
            for n, b in files.items()
        ],
    }


def test_helper_copies_checks_and_puts_in_place(tmp_path: Path) -> None:
    files = {"markers.db": b"markers", "postcodes.db": b"p" * 5000, ZIM: ZIM_BYTES}
    node = Node(files)
    node.fail_once.add(ZIM)
    ctl, data, lib = _mover(tmp_path, node)
    (data / "mesh.db").write_bytes(b"old mesh")  # the old Pi had none
    (data / "markers.db").write_bytes(b"old markers")
    job = ctl.start(_request(files, (ZIM,)))
    assert "ticket" not in job
    assert node.calls[-1][0] == "systemd-run"
    assert ctl.run_job() == 0
    assert (data / "markers.db").read_bytes() == b"markers"
    assert (data / "postcodes.db").read_bytes() == b"p" * 5000
    assert not (data / "mesh.db").exists()
    assert not (data / ".incoming").exists()
    assert (lib / ZIM).read_bytes() == ZIM_BYTES
    assert (lib / "library.xml").exists()
    flat = [" ".join(c) for c in node.calls]
    stop = flat.index("systemctl stop pimon-map.service")
    assert flat.index("systemctl start pimon-map.service") > stop
    assert any(c.startswith("kiwix-manage") for c in flat)
    st = ctl.status()
    assert st["job"]["status"] == "success" and "ticket" not in st["job"]
    assert "connection ended" in st["job"]["log"]


def test_helper_rejects_a_bad_copy(tmp_path: Path) -> None:
    files = {"markers.db": b"markers"}
    node = Node({"markers.db": b"tampered"})
    ctl, data, _ = _mover(tmp_path, node)
    req = _request(files)
    req["files"][0]["size"] = len(b"tampered")
    ctl.start(req)
    assert ctl.run_job() == 1
    assert "SHA-256" in ctl.status()["job"]["error"]
    assert not list(data.rglob("markers.db*"))
    # The map service is never stopped for a failed copy.
    assert ["systemctl", "stop", "pimon-map.service"] not in node.calls


def test_helper_refusals(tmp_path: Path) -> None:
    files = {ZIM: ZIM_BYTES}
    ctl, _, _ = _mover(tmp_path, Node(files), kiwix=False)
    with pytest.raises(HelperError, match="Kiwix"):
        ctl.start(_request(files, (ZIM,)))
    for bad in (
        {"url": "http://evil/x"},
        {"ticket": "short"},
        {"files": [{"kind": "db", "name": "hub.db", "size": 1, "sha256": "0" * 64}]},
        {
            "files": [
                {"kind": "zim", "name": "wikipedia.zim", "size": 1, "sha256": "0" * 64}
            ]
        },
    ):
        with pytest.raises(HelperError) as exc:
            ctl.start({**_request(files, (ZIM,)), **bad})
        assert exc.value.code == "invalid"
    node = Node(files)
    ctl2, _, _ = _mover(tmp_path / "b", node, map_installed=False)
    with pytest.raises(HelperError, match="Map item"):
        ctl2.start(_request({"markers.db": b"x"}))
    ctl3, _, _ = _mover(tmp_path / "c", node)
    node.active.add("pimon-kiwix.service")
    with pytest.raises(HelperError, match="ZIM download"):
        ctl3.start(_request({"markers.db": b"x"}))


def test_a_403_stops_the_copy(tmp_path: Path) -> None:
    files = {"markers.db": b"markers"}
    node = Node(files)

    def refuse(req: Any, timeout: float) -> Resp:
        raise urllib.error.HTTPError(req.full_url, 403, "no", {}, None)  # type: ignore[arg-type]

    ctl, _, _ = _mover(tmp_path, node)
    ctl._open = refuse
    ctl.start(_request(files))
    assert ctl.run_job() == 1
    assert "start it again" in ctl.status()["job"]["error"]


# ------------------------------------------------------------ the hub


def _cfg(tmp_path: Path) -> HubConfig:
    nodes = []
    for n in ("pi1", "pi2"):
        for kind in ("token", "admin"):
            f = tmp_path / f"{n}.{kind}"
            f.write_text((n[-1] + kind[0]) * 20)
            f.chmod(0o600)
        nodes.append(
            {
                "name": n,
                "url": f"http://{n}:9101",
                "token_file": str(tmp_path / f"{n}.token"),
                "admin_token_file": str(tmp_path / f"{n}.admin"),
            }
        )
    return HubConfig.model_validate(
        {
            "database": str(tmp_path / "hub" / "hub.db"),
            "image_store": str(tmp_path / "store"),
            "auth": {"username": "admin", "password_hash": hash_password(PW)},
            "nodes": nodes,
        }
    )


class Fleet:
    """pi1 and pi2's agents. pi1 may have the map; pi2 is where it moves."""

    def __init__(self, tmp_path: Path, pi1_map: bool = True) -> None:
        self.lib = tmp_path / "pi1-kiwix"
        self.lib.mkdir()
        (self.lib / ZIM).write_bytes(ZIM_BYTES)
        self.map1 = TestClient(create_map_app(self._dir(tmp_path / "pi1-map")))
        self.map1.__enter__()
        self.pi1_map = pi1_map
        self.pi1_catalogue_fails = False
        self.pi2_files: list[dict[str, Any]] = []
        self.start: dict[str, Any] | None = None
        self.job: dict[str, Any] = {
            "status": "running",
            "step": "copying",
            "bytes_done": 0,
        }

    @staticmethod
    def _dir(p: Path) -> Path:
        p.mkdir()
        return p

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            url, host = request.url, request.url.host
            if url.path == "/api/v1/metrics":
                return httpx.Response(200, json={"timestamp": time.time()})
            if url.path == "/api/v1/info":
                return httpx.Response(200, json={"model": "Pi 4"})
            if url.path == "/api/v1/catalogue":
                if host == "pi1" and self.pi1_catalogue_fails:
                    return httpx.Response(500, json={"detail": "busy"})
                items = {"kiwix": {"state": "installed"}}
                if host == "pi2" or self.pi1_map:
                    items["map"] = {"state": "installed"}
                return httpx.Response(200, json={"installed": items})
            if url.path == "/api/v1/kiwix":
                if host == "pi1":
                    return httpx.Response(
                        200,
                        json={
                            "installed": True,
                            "library_dir": str(self.lib),
                            "files": [
                                {"file": ZIM, "size": len(ZIM_BYTES)},
                                {"file": "wikipedia_en_all_2026-05.zim", "size": 9},
                            ],
                        },
                    )
                return httpx.Response(
                    200, json={"installed": True, "files": self.pi2_files}
                )
            if host == "pi1" and url.path.startswith("/api/v1/map/"):
                raw = url.raw_path.decode().removeprefix("/api/v1/map")
                keep = ("content-type", "x-pimon-user", "range")
                r = self.map1.request(
                    request.method,
                    raw,
                    content=request.content,
                    headers={k: v for k, v in request.headers.items() if k in keep},
                )
                return httpx.Response(
                    r.status_code,
                    content=r.content,
                    headers={
                        k: v
                        for k, v in r.headers.items()
                        if k in ("content-type", "content-range")
                    },
                )
            if host == "pi2" and url.path == "/api/v1/map/status":
                return httpx.Response(200, json={"markers": 0})
            if host == "pi2" and url.path == "/api/v1/mapmove/start":
                import json

                self.start = json.loads(request.content)
                return httpx.Response(200, json={"status": "starting"})
            if host == "pi2" and url.path == "/api/v1/mapmove":
                return httpx.Response(200, json={"job": self.job})
            return httpx.Response(404, json={"detail": {"code": "x", "message": "no"}})

        return httpx.MockTransport(handler)


def _auth() -> dict[str, str]:
    cred = base64.b64encode(f"admin:{PW}".encode()).decode()
    return {"Authorization": f"Basic {cred}", "X-Pimon-Request": "1"}


def _until(c: TestClient, cond: Any) -> dict[str, Any]:
    for _ in range(300):
        st = c.get("/api/maps/host").json()
        if cond(st):
            return st
        time.sleep(0.02)
    raise AssertionError(st)


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(maphost, "POLL_S", 0.01)


def test_moving_the_map_between_pis(tmp_path: Path, fast: None) -> None:
    fleet = Fleet(tmp_path)
    app = create_hub(_cfg(tmp_path), transport=fleet.transport())
    with TestClient(app) as c:
        c.headers.update(_auth())
        assert c.post("/api/maps/host/use", json={"node": "pi1"}).status_code == 200
        assert c.post("/api/maps/markers", json=MARKER).status_code == 200
        assert c.post("/api/maps/host/move", json={"target": "pi9"}).status_code == 404
        r = c.post("/api/maps/host/move", json={"target": "pi2"})
        assert r.status_code == 200, r.text
        st = _until(c, lambda s: s["move"]["status"] != "preparing" and fleet.start)
        assert st["move"]["status"] == "copying"
        start = fleet.start
        assert start is not None and start["source"] == "pi1"
        names = {(f["kind"], f["name"]) for f in start["files"]}
        assert names == {("db", "markers.db"), ("zim", ZIM)}
        # While it moves, pi1 takes no changes.
        assert c.post("/api/maps/markers", json=MARKER).status_code == 409

        # pi2's helper fetches each file with the ticket and no sign-in.
        anon = TestClient(app)
        ticket = {"X-Pimon-Map-Ticket": start["ticket"]}
        for f in start["files"]:
            url = f"/api/maps/handover/blob/{f['kind']}/{f['name']}"
            assert anon.get(url).status_code == 403
            r = anon.get(url, headers=ticket)
            assert r.status_code == 200 and _sha(r.content) == f["sha256"], url
        r = anon.get(
            f"/api/maps/handover/blob/zim/{ZIM}",
            headers={**ticket, "Range": "bytes=5-"},
        )
        assert r.status_code == 206 and r.content == ZIM_BYTES[5:]
        assert (
            anon.get("/api/maps/handover/blob/db/mesh.db", headers=ticket).status_code
            == 404
        )

        fleet.job = {"status": "success", "bytes_done": len(ZIM_BYTES)}
        st = _until(c, lambda s: s["move"]["status"] == "success")
        assert st["node"] == "pi2"
        # pi1 dropped its snapshot, so it takes changes again, and the ticket
        # is no good any more.
        assert fleet.map1.get("/handover").json()["status"] == "idle"
        url = f"/api/maps/handover/blob/zim/{ZIM}"
        assert anon.get(url, headers=ticket).status_code == 403
        audit = c.get("/api/audit").json()["entries"]
        assert any(a["action"] == "move the map from pi1" and a["ok"] for a in audit)


def test_a_failed_copy_leaves_the_map_where_it_was(tmp_path: Path, fast: None) -> None:
    fleet = Fleet(tmp_path)
    fleet.pi2_files = [{"file": ZIM, "size": len(ZIM_BYTES)}]  # already there
    app = create_hub(_cfg(tmp_path), transport=fleet.transport())
    with TestClient(app) as c:
        c.headers.update(_auth())
        c.post("/api/maps/host/use", json={"node": "pi1"})
        c.post("/api/maps/markers", json=MARKER)
        c.post("/api/maps/host/move", json={"target": "pi2"})
        _until(c, lambda s: s["move"]["status"] == "copying")
        assert fleet.start is not None
        assert [f["kind"] for f in fleet.start["files"]] == ["db"]
        fleet.job = {"status": "failed", "error": "disk full"}
        st = _until(c, lambda s: s["move"]["status"] == "failed")
        assert "disk full" in st["move"]["error"] and st["node"] == "pi1"
        assert c.post("/api/maps/markers", json=MARKER).status_code == 200


def test_the_hubs_own_map_data_moves_to_the_first_map_pi(
    tmp_path: Path, fast: None
) -> None:
    fleet = Fleet(tmp_path, pi1_map=False)
    cfg = _cfg(tmp_path)
    hub_dir = cfg.database.parent
    hub_dir.mkdir(parents=True)
    with sqlite3.connect(hub_dir / "postcodes.db") as db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
    with sqlite3.connect(cfg.database) as db:
        db.executescript(
            "CREATE TABLE map_markers (id INTEGER PRIMARY KEY, lat REAL, lon REAL,"
            " label TEXT, note TEXT, created REAL, created_by TEXT);"
            "INSERT INTO map_markers VALUES (1, 51.5, -0.1, 'Old', '', 0, 'ann');"
        )
    app = create_hub(cfg, transport=fleet.transport())
    with TestClient(app) as c:
        c.headers.update(_auth())
        st = c.get("/api/maps/host").json()
        assert st["node"] == "pi2" and st["legacy"]["available"]
        assert st["legacy"]["markers"] == 1
        assert c.post("/api/maps/host/move", json={"target": "pi2"}).status_code == 200
        st = _until(c, lambda s: s["move"]["status"] == "copying")
        assert st["move"]["source"] == "hub"
        start = fleet.start
        assert start is not None
        assert {f["name"] for f in start["files"]} == {"markers.db", "postcodes.db"}
        anon = TestClient(app)
        got = anon.get(
            "/api/maps/handover/blob/db/markers.db",
            headers={"X-Pimon-Map-Ticket": start["ticket"]},
        )
        out = tmp_path / "got.db"
        out.write_bytes(got.content)
        with sqlite3.connect(out) as db:
            assert db.execute(
                "SELECT label, created_by FROM map_markers"
            ).fetchall() == [("Old", "ann")]
        fleet.job = {"status": "success"}
        st = _until(c, lambda s: s["move"]["status"] == "success")
        assert not st["legacy"]["available"] and st["legacy"]["moved_to"] == "pi2"
        r = c.post("/api/maps/host/move", json={"target": "pi2"})
        assert r.status_code == 409


def test_roles() -> None:
    assert required_role("GET", "/api/maps/host") == "viewer"
    assert required_role("POST", "/api/maps/host/move") == "admin"
    assert required_role("POST", "/api/maps/host/use") == "admin"
    assert required_role("POST", "/api/maps/postcodes/update") == "admin"


def test_the_map_pi_survives_a_blip_but_not_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pimon.hub import maps

    # Ask the Pis afresh on every call.
    monkeypatch.setattr(maps, "LIST_TTL_S", 0.0)
    monkeypatch.setattr(maps, "REFRESH_MIN_S", 0.0)
    fleet = Fleet(tmp_path)
    app = create_hub(_cfg(tmp_path), transport=fleet.transport())
    with TestClient(app) as c:
        c.headers.update(_auth())
        assert c.post("/api/maps/host/use", json={"node": "pi1"}).status_code == 200
        fleet.pi1_catalogue_fails = True
        assert c.get("/api/maps/host").json()["node"] == "pi1"
        fleet.pi1_catalogue_fails = False
        fleet.pi1_map = False  # its Map item was removed
        st = c.get("/api/maps/host").json()
        assert (st["node"], st["hosts"]) == ("pi2", ["pi2"])
