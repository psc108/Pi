"""Helper: which disks may be written, and the write job itself."""

from __future__ import annotations

import contextlib
import hashlib
import json
import lzma
import subprocess
import threading
from collections.abc import Iterator, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from pimon.helper.config import ImagingConfig
from pimon.helper.deploy import _read_json, _write_json
from pimon.helper.imaging import (
    ImageWriter,
    Mounter,
    detect_init_format,
    disk_id,
    parse_lsblk,
    partition_path,
)
from pimon.helper.protocol import HelperError

TICKET = "T" * 43
FIRSTRUN = "systemd.run=/boot/firmware/firstrun.sh"


def _part(path: str, size: int, fstype: str, mounts: list[str] | None = None) -> dict:
    return {"name": path[5:], "path": path, "type": "part", "size": size,
            "fstype": fstype, "mountpoints": mounts or [None]}  # fmt: skip


def _disk(path: str, size: int, children: list[dict], **kw: Any) -> dict:
    return {"name": path[5:], "path": path, "type": "disk", "size": size,
            "rm": kw.get("rm", False), "ro": kw.get("ro", False),
            "tran": kw.get("tran"), "model": kw.get("model", "Reader"),
            "serial": kw.get("serial", "S1"), "mountpoints": [None],
            "children": children}  # fmt: skip


LSBLK = {
    "blockdevices": [
        _disk("/dev/mmcblk0", 32_000_000_000, [
            _part("/dev/mmcblk0p1", 512_000_000, "vfat", ["/boot/firmware"]),
            _part("/dev/mmcblk0p2", 31_000_000_000, "ext4", ["/"]),
        ], model="", serial="0x1234"),
        {"name": "mmcblk0boot0", "path": "/dev/mmcblk0boot0", "type": "disk",
         "size": 4_194_304, "ro": True},
        _disk("/dev/sda", 64_000_000_000, [
            _part("/dev/sda1", 512_000_000, "vfat"),
            _part("/dev/sda2", 8_000_000_000, "ext4"),
        ], rm=True, tran="usb", model="SD Reader", serial="000000000272"),
        _disk("/dev/sdb", 500_000_000_000, [
            _part("/dev/sdb1", 500_000_000_000, "ext4", ["/srv/data"]),
        ], tran="usb", model="SSD"),
        _disk("/dev/sdc", 0, [], rm=True, tran="usb", model="Empty Reader"),
        _disk("/dev/sdd", 16_000_000_000, [
            _part("/dev/sdd1", 16_000_000_000, "swap", ["[SWAP]"]),
        ], tran="usb"),
        {"name": "loop0", "path": "/dev/loop0", "type": "loop", "size": 1},
    ]
}  # fmt: skip


def test_only_unused_disks_are_writable() -> None:
    disks = {d["path"]: d for d in parse_lsblk(LSBLK, set())}
    assert set(disks) == {
        "/dev/mmcblk0",
        "/dev/sda",
        "/dev/sdb",
        "/dev/sdc",
        "/dev/sdd",
    }
    assert disks["/dev/sda"]["usable"] and disks["/dev/sda"]["removable"]
    assert [p["path"] for p in disks["/dev/sda"]["partitions"]] == [
        "/dev/sda1", "/dev/sda2"
    ]  # fmt: skip
    assert disks["/dev/mmcblk0"]["system"]
    assert disks["/dev/mmcblk0"]["reason"] == "this node runs from it"
    assert disks["/dev/sdb"]["reason"] == "mounted at /srv/data"
    assert disks["/dev/sdc"]["reason"] == "no media in the reader"
    assert disks["/dev/sdd"]["reason"] == "used for swap"
    assert not any(disks[p]["usable"] for p in disks if p != "/dev/sda")


def test_disk_id_changes_with_the_card() -> None:
    a = disk_id("/dev/sda", "S1", 64, "Reader")
    assert a != disk_id("/dev/sda", "S2", 64, "Reader")
    assert a != disk_id("/dev/sda", "S1", 32, "Reader")
    assert partition_path("/dev/sda", 1) == "/dev/sda1"
    assert partition_path("/dev/mmcblk0", 2) == "/dev/mmcblk0p2"
    assert partition_path("/dev/nvme0n1", 1) == "/dev/nvme0n1p1"


def test_init_format_detection(tmp_path: Path) -> None:
    boot, root = tmp_path / "boot", tmp_path / "root"
    boot.mkdir()
    (boot / "cmdline.txt").write_text("console=tty1 root=PARTUUID=x\n")
    assert detect_init_format(boot, None) == "systemd"
    (root / "etc/cloud").mkdir(parents=True)
    (root / "etc/cloud/cloud.cfg").write_text("")
    assert detect_init_format(boot, root) == "cloudinit-rpi"
    assert detect_init_format(tmp_path / "empty", None) is None


# ---------------------------------------------------------------- start()


class Runner:
    def __init__(self, lsblk: dict = LSBLK) -> None:
        self.lsblk = lsblk
        self.cmds: list[list[str]] = []

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        self.cmds.append(list(cmd))
        out = ""
        if cmd[0] == "lsblk":
            out = json.dumps(self.lsblk)
        elif cmd[:2] == ["systemctl", "is-active"]:
            out = "inactive\n"
        return subprocess.CompletedProcess(list(cmd), 0, out, "")


def _request(**kw: Any) -> dict[str, Any]:
    sda = next(d for d in parse_lsblk(LSBLK, set()) if d["path"] == "/dev/sda")
    req = {
        "disk": "/dev/sda",
        "disk_id": sda["id"],
        "image_name": "Raspberry Pi OS Lite",
        "source": {
            "url": "http://192.168.1.182:8080/api/images/blob/3",
            "ticket": TICKET,
            "sha256": "a" * 64,
            "image_size": 2_000_000_000,
            "compression": "xz",
        },
        "customise": {"mode": "join", "cloudinit-rpi": {"files": {"user-data": "x"}}},
    }
    req.update(kw)
    return req


def test_start_launches_the_job_and_hides_the_ticket(tmp_path: Path) -> None:
    run = Runner()
    w = ImageWriter(ImagingConfig(state_dir=tmp_path), run)
    job = w.start(_request())
    assert any(c[0] == "systemd-run" and "--unit=pimon-image.service" in c
               for c in run.cmds)  # fmt: skip
    assert "ticket" not in job["source"] and "customise" not in job
    # The job itself reads the ticket from its root-only state file.
    assert _read_json(tmp_path / "state.json")["source"]["ticket"] == TICKET


@pytest.mark.parametrize(
    ("change", "code", "words"),
    [
        ({"disk": "/dev/mmcblk0"}, "conflict", "not the disk you picked"),
        ({"disk_id": "0" * 16}, "conflict", "not the disk you picked"),
        ({"disk": "/dev/sdz"}, "not_found", "not a disk"),
        ({"source": {"url": "http://evil/x"}}, "invalid", "hub image address"),
    ],
)
def test_start_refuses(tmp_path: Path, change: dict, code: str, words: str) -> None:
    req = _request()
    if "source" in change:
        req["source"] = {**req["source"], **change.pop("source")}
    req.update(change)
    w = ImageWriter(ImagingConfig(state_dir=tmp_path), Runner())
    with pytest.raises(HelperError) as exc:
        w.start(req)
    assert exc.value.code == code and words in exc.value.message


def test_start_refuses_the_system_disk_even_with_its_id(tmp_path: Path) -> None:
    mmc = next(d for d in parse_lsblk(LSBLK, set()) if d["path"] == "/dev/mmcblk0")
    w = ImageWriter(ImagingConfig(state_dir=tmp_path), Runner())
    with pytest.raises(HelperError) as exc:
        w.start(_request(disk="/dev/mmcblk0", disk_id=mmc["id"]))
    assert exc.value.code == "forbidden" and "runs from it" in exc.value.message


def test_start_refuses_an_image_bigger_than_the_disk(tmp_path: Path) -> None:
    req = _request()
    req["source"]["image_size"] = 100_000_000_000
    with pytest.raises(HelperError, match="the image needs"):
        ImageWriter(ImagingConfig(state_dir=tmp_path), Runner()).start(req)


# ---------------------------------------------------------------- the job


def _serve(blob: bytes) -> tuple[HTTPServer, list[dict[str, str]]]:
    seen: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            seen.append(dict(self.headers))
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


class FakeMounter(Mounter):
    def __init__(self, boot: Path, root: Path) -> None:
        self.boot, self.root = boot, root

    def reread(self, disk: str) -> None:
        pass

    @contextlib.contextmanager
    def mounted(self, dev: str, readonly: bool = False) -> Iterator[Path | None]:
        yield self.root if readonly else self.boot


def _job(tmp_path: Path, image: bytes, blob: bytes, url: str, **src: Any) -> Path:
    disk = tmp_path / "disk.img"
    disk.write_bytes(b"\xff" * (len(image) + 4096))
    state = tmp_path / "state"
    _write_json(state / "state.json", {
        "status": "starting", "image": "test", "mode": "join",
        "disk": {"path": str(disk)},
        "source": {"url": url, "ticket": TICKET,
                   "sha256": hashlib.sha256(image).hexdigest(),
                   "image_size": len(image), "compression": "xz", **src},
        "init_format": None,
        "customise": {"mode": "join",
                      "cloudinit-rpi": {"files": {"user-data": "#cloud-config\n"}},
                      "systemd": {"files": {"firstrun.sh": "#!/bin/bash\n"},
                                  "cmdline_append": FIRSTRUN}},
    })  # fmt: skip
    return disk


def test_write_verify_and_first_boot_files(tmp_path: Path) -> None:
    image = bytes(range(256)) * 40_000 + b"tail"
    blob = lzma.compress(image)
    server, seen = _serve(blob)
    disk = _job(tmp_path, image, blob, f"http://127.0.0.1:{server.server_port}/x")
    boot, root = tmp_path / "boot", tmp_path / "root"
    boot.mkdir()
    (boot / "cmdline.txt").write_text("console=tty1 root=PARTUUID=abc rootwait\n")
    root.mkdir()
    w = ImageWriter(ImagingConfig(state_dir=tmp_path / "state"), Runner())
    try:
        assert w.run_job(FakeMounter(boot, root)) == 0
    finally:
        server.shutdown()
    assert disk.read_bytes()[: len(image)] == image
    assert seen[0]["X-Pimon-Image-Ticket"] == TICKET
    # No cloud-init in this image: the firstrun.sh way, as Imager does it.
    assert (boot / "firstrun.sh").read_text() == "#!/bin/bash\n"
    assert (boot / "cmdline.txt").read_text() == (
        "console=tty1 root=PARTUUID=abc rootwait "
        "systemd.run=/boot/firmware/firstrun.sh\n"
    )
    job = _read_json(tmp_path / "state/state.json")
    assert job["status"] == "done" and job["written"] == len(image)
    assert job["verified"] == len(image)
    assert "ticket" not in job["source"]
    assert "sha256 matches" in (tmp_path / "state/image.log").read_text()


def test_a_bad_image_is_refused_and_the_disk_spoiled(tmp_path: Path) -> None:
    image = b"good" * 300_000
    server, _ = _serve(lzma.compress(b"evil" * 300_000))
    disk = _job(tmp_path, image, b"", f"http://127.0.0.1:{server.server_port}/x")
    w = ImageWriter(ImagingConfig(state_dir=tmp_path / "state"), Runner())
    try:
        assert w.run_job(FakeMounter(tmp_path, tmp_path)) == 1
    finally:
        server.shutdown()
    job = _read_json(tmp_path / "state/state.json")
    assert job["status"] == "failed" and "did not check out" in job["error"]
    assert disk.read_bytes()[: 1024 * 1024] == b"\0" * (1024 * 1024)


# ---------------------------------------------------------------- profiles


def test_cmdline_edits() -> None:
    from pimon.helper.imaging import edit_cmdline

    line = "console=serial0,115200 console=tty1 root=PARTUUID=ab rootwait quiet"
    assert edit_cmdline(line, ["cgroup_memory=1", "cgroup_enable=memory"], []) == (
        line + " cgroup_memory=1 cgroup_enable=memory"
    )
    # Same key: replaced. console= can appear twice: added alongside.
    assert "rootwait=0" not in edit_cmdline(line, ["rootwait"], [])
    out = edit_cmdline(line, ["root=/dev/sda2", "console=ttyAMA0"], ["quiet"])
    assert out == (
        "console=serial0,115200 console=tty1 rootwait root=/dev/sda2 console=ttyAMA0"
    )
    # A bare key removes every value of it; key=value removes just that one.
    assert edit_cmdline(line, [], ["console"]) == "root=PARTUUID=ab rootwait quiet"
    assert edit_cmdline(line, [], ["console=tty1"]).count("console=") == 1


def test_config_block_is_replaced_not_repeated(tmp_path: Path) -> None:
    from pimon.helper.imaging import apply_boot_edits

    (tmp_path / "config.txt").write_text("dtparam=audio=on\n[cm4]\notg_mode=1\n")
    (tmp_path / "cmdline.txt").write_text("console=tty1 root=PARTUUID=ab\n")
    edits = {"name": "ssd", "config_txt": ["dtparam=pciex1"], "cmdline_add": [],
             "cmdline_remove": []}  # fmt: skip
    apply_boot_edits(tmp_path, edits)
    apply_boot_edits(tmp_path, {**edits, "config_txt": ["dtparam=pciex1_gen=3"]})
    text = (tmp_path / "config.txt").read_text()
    assert text.count("# >>> pimon profile") == 1
    assert "dtparam=pciex1_gen=3" in text and "dtparam=pciex1\n" not in text
    # The image's own [cm4] section doesn't swallow the profile's lines.
    assert "[cm4]\notg_mode=1\n\n# >>> pimon profile: ssd\n[all]\n" in text
