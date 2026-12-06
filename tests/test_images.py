"""Hub: the image store, ticketed downloads, and write requests to a node."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import lzma
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from pimon.hub.app import create_app
from pimon.hub.auth import hash_password
from pimon.hub.config import HubConfig
from pimon.hub.firstboot import FirstBoot, Join, render
from pimon.hub.images import flatten_catalogue

PW = "correct horse battery"
CSRF = {"X-Pimon-Request": "1"}
IMAGE = b"raspberry pi os " * 50_000
KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq3v0O6PZ3v6g2m1Jxw0yLx4m8VvJrj2bYq0n7mS7rW"
    " me@stourport"
)
SETTINGS = {
    "hostname": "pi-new",
    "user": "scottp",
    "password": "a long password",
    "ssh_keys": [KEY],
    "timezone": "Europe/London",
    "keyboard": "gb",
}


def _cfg(tmp_path: Path, **extra: Any) -> HubConfig:
    (tmp_path / "pi1.token").write_text("t" * 40)
    (tmp_path / "pi1.admin").write_text("a" * 40)
    return HubConfig.model_validate(
        {
            "database": str(tmp_path / "db" / "hub.db"),
            "image_store": str(tmp_path / "store"),
            "auth": {"username": "admin", "password_hash": hash_password(PW)},
            "nodes": [{"name": "pi1", "url": "http://pi1:9101",
                       "token_file": str(tmp_path / "pi1.token"),
                       "admin_token_file": str(tmp_path / "pi1.admin")}],
            **extra,
        }
    )  # fmt: skip


def _auth() -> dict[str, str]:
    cred = base64.b64encode(f"admin:{PW}".encode()).decode()
    return {"Authorization": f"Basic {cred}", **CSRF}


class Agent:
    def __init__(self) -> None:
        self.starts: list[dict[str, Any]] = []
        self.refuse: str | None = None

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v1/metrics":
                return httpx.Response(200, json={"timestamp": time.time()})
            if path == "/api/v1/info":
                return httpx.Response(200, json={"model": "Pi 4"})
            if path == "/api/v1/image/start":
                if self.refuse:
                    return httpx.Response(
                        409,
                        json={"detail": {"code": "conflict", "message": self.refuse}},
                    )
                self.starts.append(json.loads(request.content))
                return httpx.Response(200, json={"status": "starting"})
            return httpx.Response(404)

        return httpx.MockTransport(handler)


def _wait_ready(c: TestClient, name: str) -> dict[str, Any]:
    for _ in range(200):
        rows = c.get("/api/images", headers=_auth()).json()["images"]
        row = next((r for r in rows if r["name"] == name), None)
        if row and row["status"] in ("ready", "failed"):
            return row
        time.sleep(0.05)
    raise AssertionError(f"{name} never finished: {row}")


def test_catalogue_keeps_raspberry_pi_os_images() -> None:
    entry = {"name": "Raspberry Pi OS Lite (64-bit)", "release_date": "2026-12-05",
             "url": "https://downloads.raspberrypi.com/x/2026-12-05-lite.img.xz",
             "extract_size": 3, "extract_sha256": "a" * 64,
             "init_format": "cloudinit-rpi", "devices": ["pi4-64bit"]}  # fmt: skip
    data = {"os_list": [
        entry,
        {"name": "Raspberry Pi OS (other)", "subitems": [entry]},  # listed twice
        {"name": "Ubuntu", "subitems": [{**entry, "name": "Ubuntu Server"}]},
        {"name": "Raspberry Pi OS (bad)", "url": "http://elsewhere/x.img.xz"},
    ]}  # fmt: skip
    out = flatten_catalogue(data)
    assert [e["name"] for e in out] == ["Raspberry Pi OS Lite (64-bit)"]
    assert out[0]["init_format"] == "cloudinit-rpi" and out[0]["image_size"] == 3


def test_folder_images_are_checked_and_served_only_with_a_ticket(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "mine"
    folder.mkdir()
    (folder / "custom.img.xz").write_bytes(lzma.compress(IMAGE))
    (folder / "notes.txt").write_text("ignored")
    app = create_app(_cfg(tmp_path, image_dirs=[str(folder)]),
                     transport=Agent().transport())  # fmt: skip
    with TestClient(app) as c:
        row = _wait_ready(c, "custom.img.xz")
        assert row["status"] == "ready", row
        assert row["sha256"] == hashlib.sha256(IMAGE).hexdigest()
        assert row["image_size"] == len(IMAGE) and row["source"] == "folder"
        assert "path" not in row
        # No sign-in on this path, but no ticket, no image.
        url = f"/api/images/blob/{row['id']}"
        assert c.get(url).status_code == 403
        assert c.get(url, headers={"X-Pimon-Image-Ticket": "x" * 43}).status_code == 403
        ticket = app.state.images.ticket(row["id"], "pi1")
        r = c.get(url, headers={"X-Pimon-Image-Ticket": ticket})
        assert r.status_code == 200 and lzma.decompress(r.content) == IMAGE
        other = c.get(
            f"/api/images/blob/{row['id'] + 1}",
            headers={"X-Pimon-Image-Ticket": ticket},
        )
        assert other.status_code == 403
        # Folder images are yours: the hub won't delete them.
        assert c.delete(f"/api/images/{row['id']}", headers=_auth()).status_code == 409


def test_upload_is_checked(tmp_path: Path) -> None:
    with TestClient(create_app(_cfg(tmp_path), transport=Agent().transport())) as c:
        assert (
            c.post("/api/images/upload?name=x.img.gz", content=b"x").status_code == 401
        )
        r = c.post("/api/images/upload?name=../evil.img", content=b"x", headers=_auth())
        assert r.status_code == 422
        r = c.post("/api/images/upload?name=my build.img.gz",
                   content=gzip.compress(IMAGE), headers=_auth())  # fmt: skip
        assert r.status_code == 200, r.text
        row = _wait_ready(c, "my build.img.gz")
        assert row["sha256"] == hashlib.sha256(IMAGE).hexdigest()
        assert c.delete(f"/api/images/{row['id']}", headers=_auth()).status_code == 200
        assert list((tmp_path / "store").iterdir()) == []


def _catalogue_app(tmp_path: Path, blob: bytes) -> Any:
    app = create_app(_cfg(tmp_path), transport=Agent().transport())
    images = app.state.images
    url = "https://downloads.raspberrypi.com/raspios_lite_arm64/test-lite.img.xz"
    images._catalogue = (time.time(), [{
        "name": "Raspberry Pi OS Lite (64-bit)", "url": url,
        "release_date": "2026-12-05", "image_size": len(IMAGE),
        "download_size": len(blob), "sha256": hashlib.sha256(IMAGE).hexdigest(),
        "init_format": "cloudinit-rpi", "devices": ["pi4-64bit"],
    }])  # fmt: skip
    images._transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content=blob)
    )
    return app, url


def test_catalogue_download_is_verified(tmp_path: Path) -> None:
    app, url = _catalogue_app(tmp_path, lzma.compress(IMAGE))
    with TestClient(app) as c:
        assert c.post("/api/images/fetch", json={"url": "https://evil/x.img.xz"},
                      headers=_auth()).status_code == 404  # fmt: skip
        r = c.post("/api/images/fetch", json={"url": url}, headers=_auth())
        assert r.status_code == 200, r.text
        row = _wait_ready(c, "Raspberry Pi OS Lite (64-bit) (2026-12-05)")
        assert row["status"] == "ready" and row["init_format"] == "cloudinit-rpi"
        r = c.post("/api/images/fetch", json={"url": url}, headers=_auth())
        assert r.status_code == 409  # already there


def test_a_tampered_download_is_refused_and_deleted(tmp_path: Path) -> None:
    app, url = _catalogue_app(tmp_path, lzma.compress(b"tampered" * 1000))
    with TestClient(app) as c:
        c.post("/api/images/fetch", json={"url": url}, headers=_auth())
        row = _wait_ready(c, "Raspberry Pi OS Lite (64-bit) (2026-12-05)")
        assert row["status"] == "failed" and "published SHA-256" in row["error"]
        assert list((tmp_path / "store").iterdir()) == []


def _ready_image(c: TestClient) -> int:
    r = c.post("/api/images/upload?name=os.img.xz", content=lzma.compress(IMAGE),
               headers=_auth())  # fmt: skip
    assert r.status_code == 200, r.text
    return _wait_ready(c, "os.img.xz")["id"]


def _write(c: TestClient, image_id: int, mode: str, **kw: Any) -> httpx.Response:
    body = {
        "image_id": image_id,
        "disk": "/dev/sda",
        "disk_id": "0123456789abcdef",
        "mode": mode,
        "settings": {**SETTINGS, **kw.pop("settings", {})},
        **kw,
    }
    return c.post("/api/nodes/pi1/image/start", json=body, headers=_auth())


def test_standalone_write_sends_ticket_and_first_boot_files(tmp_path: Path) -> None:
    agent = Agent()
    app = create_app(_cfg(tmp_path), transport=agent.transport())
    with TestClient(app) as c:
        image_id = _ready_image(c)
        r = _write(c, image_id, "standalone")
        assert r.status_code == 200, r.text
        sent = agent.starts[0]
        src = sent["source"]
        assert src["port"] == 8080 and src["image_id"] == image_id
        assert src["sha256"] == hashlib.sha256(IMAGE).hexdigest()
        assert src["compression"] == "xz" and len(src["ticket"]) >= 32
        # The ticket the node got opens exactly this image.
        blob = c.get(f"/api/images/blob/{image_id}",
                     headers={"X-Pimon-Image-Ticket": src["ticket"]})  # fmt: skip
        assert blob.status_code == 200
        user_data = sent["customise"]["cloudinit-rpi"]["files"]["user-data"]
        assert "install.sh" not in user_data
        cfg = yaml.safe_load(user_data)
        assert cfg["hostname"] == "pi-new" and cfg["users"][0]["name"] == "scottp"
        assert cfg["users"][0]["passwd"].startswith("$6$")
        assert "a long password" not in json.dumps(sent)
        assert sent["customise"]["systemd"]["cmdline_append"].startswith("systemd.run=")
        audit = c.get("/api/audit", headers=_auth()).json()["entries"]
        assert audit[0]["action"].startswith("write os.img.xz to /dev/sda as pi-new")


def test_join_write_makes_a_one_use_code(tmp_path: Path) -> None:
    agent = Agent()
    cfg = _cfg(tmp_path, pimon_repo="https://github.com/example/Pi.git",
               join_url="http://192.168.1.182:8080")  # fmt: skip
    with TestClient(create_app(cfg, transport=agent.transport())) as c:
        image_id = _ready_image(c)
        assert (
            _write(c, image_id, "join", settings={"hostname": "pi1"}).status_code == 409
        )
        r = _write(c, image_id, "join", assess=True)
        assert r.status_code == 200, r.text
        user_data = agent.starts[0]["customise"]["cloudinit-rpi"]["files"]["user-data"]
        script = yaml.safe_load(user_data)["write_files"][0]["content"]
        assert "--join http://192.168.1.182:8080 --code pmj-" in script
        assert "--name pi-new" in script
        assert "git clone https://github.com/example/Pi.git" in script
        codes = c.get("/api/cluster", headers=_auth()).json()["codes"]
        assert len(codes) == 1 and codes[0]["uses_left"] == 1
        # A refused write takes its join code back.
        agent.refuse = "an image write is running"
        r = _write(c, image_id, "join", settings={"hostname": "pi-other"})
        assert r.status_code == 409
        assert len(c.get("/api/cluster", headers=_auth()).json()["codes"]) == 1


def test_join_needs_the_repo(tmp_path: Path) -> None:
    with TestClient(create_app(_cfg(tmp_path), transport=Agent().transport())) as c:
        r = _write(c, _ready_image(c), "join")
        assert r.status_code == 409 and "pimon_repo" in r.text


def test_nobody_can_log_in_is_refused() -> None:
    with pytest.raises(ValueError, match="nobody can log in"):
        FirstBoot.model_validate({"hostname": "pi", "user": "me"})
    with pytest.raises(ValueError, match="reserved"):
        FirstBoot.model_validate({**SETTINGS, "user": "root"})


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_firstrun_script_is_valid_bash(tmp_path: Path) -> None:
    fb = FirstBoot.model_validate(
        {**SETTINGS, "password": None,
         "wifi": {"ssid": "Home Net", "password": "wifi pass 123", "country": "GB"}}
    )  # fmt: skip
    join = Join(
        url="https://pimon.pi.home.arpa",
        code="pmj-abcdefghijkl",
        repo="https://github.com/example/Pi.git",
        ca_fingerprint="ab" * 32,
    )
    out = render(fb, "join", join)
    script = out["systemd"]["files"]["firstrun.sh"]
    (tmp_path / "firstrun.sh").write_text(script)
    assert subprocess.run(["bash", "-n", str(tmp_path / "firstrun.sh")]).returncode == 0
    assert 'passwd -l "${NEW_USER}"' in script  # no password: locked, keys only
    assert "--ca-fingerprint" in script and "pimon-firstboot.service" in script
    net = yaml.safe_load(out["cloudinit-rpi"]["files"]["network-config"])
    assert net["network"]["wifis"]["wlan0"]["access-points"]["Home Net"]
    if shutil.which("cloud-init"):
        ud = tmp_path / "user-data"
        ud.write_text(out["cloudinit-rpi"]["files"]["user-data"])
        proc = subprocess.run(["cloud-init", "schema", "-c", str(ud)],
                              capture_output=True, text=True)  # fmt: skip
        assert proc.returncode == 0, proc.stdout + proc.stderr
