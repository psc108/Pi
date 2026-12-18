"""The Kiwix item's ZIM files: the library list, and downloading on a node."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import subprocess
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from pimon.catalogue.zim import (
    ZimError,
    book_of,
    check_file,
    check_path,
    parse_library,
    parse_metalink,
)
from pimon.helper.catalogue import CatalogueController
from pimon.helper.config import CatalogueConfig, KiwixConfig
from pimon.helper.kiwix import UNIT, KiwixController
from pimon.helper.osupdate import CATALOGUE_UNIT
from pimon.helper.protocol import HelperError
from pimon.hub.kiwix import KiwixLibrary

FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/">
  <entry>
    <title>Wikipedia</title><summary>The free encyclopedia</summary>
    <language>eng</language><name>wikipedia_en_all</name><flavour>mini</flavour>
    <category>wikipedia</category><tags>wikipedia;_pictures:no</tags>
    <articleCount>18095848</articleCount>
    <link rel="http://opds-spec.org/acquisition/open-access" type="application/x-zim"
      href="https://lb.download.kiwix.org/zim/wikipedia/wikipedia_en_all_mini_2026-09.zim.meta4"
      length="14386799616"/>
  </entry>
  <entry>
    <title>Elsewhere</title><language>eng</language>
    <link type="application/x-zim" href="https://evil.example/zim/x/x_2026-01.zim.meta4"/>
  </entry>
  <entry>
    <title>Climbing</title><language>eng,fra</language><category></category>
    <link type="application/x-zim" length="1000"
      href="https://download.kiwix.org/zim/other/climbing_en_2025-12.zim.meta4"/>
  </entry>
  <entry><title>No file</title></entry>
</feed>"""

NAME = "climbing_en_2026-11.zim"
PATH = f"other/{NAME}"
BODY = bytes(range(256)) * 40  # 10 KiB
SHA = hashlib.sha256(BODY).hexdigest()
MIRROR = f"https://mirror.example/kiwix/zim/other/{NAME}"


def metalink(sha: str = SHA, size: int = len(BODY)) -> bytes:
    return f"""<?xml version="1.0"?>
<metalink xmlns="urn:ietf:params:xml:ns:metalink">
  <publisher><name>Kiwix</name><url>https://kiwix.org</url></publisher>
  <file name="{NAME}">
    <size>{size}</size>
    <hash type="md5">00</hash>
    <hash type="sha-256">{sha}</hash>
    <url location="se" priority="2">https://other.example/{NAME}</url>
    <url location="nl" priority="1">{MIRROR}</url>
    <url location="xx" priority="0">http://plain.example/{NAME}</url>
    <url location="yy" priority="0">https://wrong.example/something-else.zim</url>
  </file>
</metalink>""".encode()


# ------------------------------------------------------------ parsing


def test_library_feed_becomes_entries() -> None:
    entries = parse_library(FEED)
    assert [e["path"] for e in entries] == [
        "other/climbing_en_2025-12.zim",
        "wikipedia/wikipedia_en_all_mini_2026-09.zim",
    ]
    climbing, wiki = entries
    assert climbing["category"] == "other"  # from the folder when none is given
    assert climbing["language"] == "eng,fra"
    assert wiki == {
        "path": "wikipedia/wikipedia_en_all_mini_2026-09.zim",
        "book": "wikipedia_en_all_mini",
        "date": "2026-09",
        "title": "Wikipedia",
        "summary": "The free encyclopedia",
        "language": "eng",
        "category": "wikipedia",
        "flavour": "mini",
        "size": 14386799616,
        "articles": 18095848,
        "pictures": False,
    }
    with pytest.raises(ZimError):
        parse_library(b"<feed")


def test_metalink_gives_checksum_and_https_mirrors_in_order() -> None:
    meta = parse_metalink(metalink(), NAME)
    assert meta == {
        "size": len(BODY),
        "sha256": SHA,
        "urls": [MIRROR, f"https://other.example/{NAME}"],
    }
    with pytest.raises(ZimError, match="does not describe"):
        parse_metalink(metalink(), "other.zim")
    with pytest.raises(ZimError, match="no size or SHA-256"):
        parse_metalink(metalink(sha="nothex"), NAME)


def test_paths_and_names_are_strict() -> None:
    assert check_path(PATH) == PATH
    for bad in ("../etc/passwd.zim", "other/../x.zim", "a/b/c.zim", "other/x.txt",
                "https://evil/x.zim", "Other/x.zim", "other/.x.zim", 5):  # fmt: skip
        with pytest.raises(ZimError):
            check_path(bad)
    assert check_file(NAME) == NAME
    for bad in ("other/x.zim", ".x.zim", "x..zim", "library.xml"):
        with pytest.raises(ZimError):
            check_file(bad)
    assert book_of("wikipedia_en_all_maxi_2026-08.zim") == (
        "wikipedia_en_all_maxi",
        "2026-08",
    )
    assert book_of("custom.zim") == ("custom", "")


# ------------------------------------------------------------ on the node


class FakeResponse(io.BytesIO):
    def __init__(
        self, body: bytes, status: int = 200, headers: dict[str, str] | None = None
    ):
        super().__init__(body)
        self.status = status
        self.headers = headers or {}


class FakeNet:
    """Answers urllib requests: the metalink, then each mirror as told."""

    def __init__(self) -> None:
        self.meta = metalink()
        self.mirrors: dict[str, Any] = {}  # url -> "ok" | "short" | "full" | int status
        self.calls: list[tuple[str, str | None]] = []

    def __call__(self, req: urllib.request.Request, timeout: float) -> FakeResponse:
        url = req.full_url
        rng = req.get_header("Range")
        self.calls.append((url, rng))
        if url.endswith(".meta4"):
            assert url == f"https://download.kiwix.org/zim/{PATH}.meta4"
            return FakeResponse(self.meta)
        how = self.mirrors.get(url, 404)
        if isinstance(how, int):
            raise urllib.error.HTTPError(url, how, "nope", {}, None)  # type: ignore[arg-type]
        start = int(rng.removeprefix("bytes=").rstrip("-")) if rng else 0
        if how == "full":  # ignores Range
            return FakeResponse(BODY)
        body = BODY[start:]
        if how == "short":
            body = body[: len(body) // 2]
            self.mirrors[url] = "ok"  # the next try gets the rest
        return FakeResponse(
            body, 206, {"Content-Range": f"bytes {start}-{len(BODY) - 1}/{len(BODY)}"}
        )


class FakeRunner:
    def __init__(self) -> None:
        self.active: set[str] = set()
        self.calls: list[list[str]] = []
        self.manage_fails: set[str] = set()

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        if cmd[:2] == ["systemctl", "is-active"]:
            state = "active" if cmd[2] in self.active else "inactive"
            return subprocess.CompletedProcess(cmd, 0, state + "\n", "")
        if cmd[0] == "kiwix-manage":
            rc = 1 if Path(cmd[3]).name in self.manage_fails else 0
            return subprocess.CompletedProcess(cmd, rc, "", "bad zim" if rc else "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def setup(tmp_path: Path) -> tuple[KiwixController, FakeRunner, FakeNet, Path]:
    library = tmp_path / "kiwix"
    library.mkdir()
    runner, net = FakeRunner(), FakeNet()
    ctl = KiwixController(
        KiwixConfig(state_dir=tmp_path / "state"), runner, lambda: library,
        opener=net, sleep=lambda _: None,
    )  # fmt: skip
    return ctl, runner, net, library


def run(ctl: KiwixController, runner: FakeRunner, paths: list[str]) -> int:
    ctl.download(paths)
    launch = next(c for c in runner.calls if c[0] == "systemd-run")
    assert f"--unit={UNIT}" in launch
    return ctl.run_job()


def test_download_checks_and_adds_the_file(setup) -> None:  # type: ignore[no-untyped-def]
    ctl, runner, net, library = setup
    net.mirrors[MIRROR] = "ok"
    (library / "climbing_en_2025-12.zim").write_bytes(b"old edition")
    (library / "climbing_en_2027-01.zim").write_bytes(b"newer, kept")
    assert run(ctl, runner, [PATH]) == 0
    assert (library / NAME).read_bytes() == BODY
    assert not (library / "climbing_en_2025-12.zim").exists()  # replaced
    assert (library / "climbing_en_2027-01.zim").exists()
    assert not list(library.glob(".*.part"))
    added = [c[3] for c in runner.calls if c[0] == "kiwix-manage"]
    assert [Path(a).name for a in added] == [
        "climbing_en_2026-11.zim",
        "climbing_en_2027-01.zim",
    ]
    assert (library / "library.xml").exists() and not (
        library / ".library.xml.new"
    ).exists()
    st = ctl.status()
    assert st["job"]["status"] == "success" and st["job"]["done"] == [PATH]
    assert {f["file"] for f in st["files"]} == {NAME, "climbing_en_2027-01.zim"}
    # The best mirror first, never the plain-HTTP one.
    assert [u for u, _ in net.calls if not u.endswith(".meta4")] == [MIRROR]


def test_download_resumes_and_falls_back_to_other_mirrors(setup) -> None:  # type: ignore[no-untyped-def]
    ctl, runner, net, library = setup
    (library / f".{NAME}.part").write_bytes(BODY[:1000])  # from an earlier try
    net.mirrors[MIRROR] = 503
    net.mirrors[f"https://other.example/{NAME}"] = "short"
    assert run(ctl, runner, [PATH]) == 0
    assert (library / NAME).read_bytes() == BODY
    ranges = [r for u, r in net.calls if u == f"https://other.example/{NAME}"]
    assert (
        ranges[0] == "bytes=1000-"
        and ranges[1] == f"bytes={1000 + (len(BODY) - 1000) // 2}-"
    )


def test_a_mirror_ignoring_the_range_restarts_cleanly(setup) -> None:  # type: ignore[no-untyped-def]
    ctl, runner, net, library = setup
    (library / f".{NAME}.part").write_bytes(BODY[:500])
    net.mirrors[MIRROR] = "full"
    assert run(ctl, runner, [PATH]) == 0
    assert (library / NAME).read_bytes() == BODY


def test_a_bad_checksum_deletes_the_download(setup) -> None:  # type: ignore[no-untyped-def]
    ctl, runner, net, library = setup
    net.meta = metalink(sha="0" * 64)
    net.mirrors[MIRROR] = "ok"
    assert run(ctl, runner, [PATH]) == 1
    assert not list(library.iterdir())
    job = ctl.status()["job"]
    assert job["status"] == "failed" and "SHA-256" in job["error"]


def test_no_room_fails_before_downloading(setup, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    ctl, runner, net, library = setup
    net.mirrors[MIRROR] = "ok"
    import pimon.helper.kiwix as mod

    monkeypatch.setattr(
        mod.shutil,
        "disk_usage",
        lambda _: type("U", (), {"free": 100, "total": 1000})(),
    )
    assert run(ctl, runner, [PATH]) == 1
    assert "only 100 B free" in ctl.status()["job"]["error"]
    assert [u for u, _ in net.calls] == [f"https://download.kiwix.org/zim/{PATH}.meta4"]


def test_requests_are_checked(setup) -> None:  # type: ignore[no-untyped-def]
    ctl, runner, _, library = setup
    for bad in ([], ["../x.zim"], [PATH] * 21, "other/x.zim"):
        with pytest.raises(HelperError) as e:
            ctl.download(bad)
        assert e.value.code == "invalid"
    runner.active.add(CATALOGUE_UNIT)
    with pytest.raises(HelperError, match="catalogue"):
        ctl.download([PATH])
    runner.active = {UNIT}
    with pytest.raises(HelperError, match="already running"):
        ctl.download([PATH])
    with pytest.raises(HelperError, match="stop it first"):
        ctl.delete(NAME)
    ctl._library_dir = lambda: None
    with pytest.raises(HelperError, match="install the Kiwix server"):
        ctl.download([PATH])
    assert ctl.status()["installed"] is False


def test_delete_and_stop(setup) -> None:  # type: ignore[no-untyped-def]
    ctl, runner, _, library = setup
    (library / NAME).write_bytes(b"x")
    (library / f".{NAME}.part").write_bytes(b"xy")
    st = ctl.status()
    assert st["partial"] == [{"file": NAME, "size": 2}]
    with pytest.raises(HelperError):
        ctl.delete("../library.xml")
    st = ctl.delete(NAME)
    assert st["files"] == [] and (library / "library.xml").exists()
    ctl.delete(NAME, partial=True)
    assert not list(library.glob("*.part")) and not list(library.glob(".*.part"))
    with pytest.raises(HelperError, match="no download"):
        ctl.cancel()
    runner.active.add(UNIT)
    ctl.cfg.state_dir.mkdir(parents=True)
    (ctl.cfg.state_dir / "job.json").write_text(
        json.dumps({"status": "running", "started": 0})
    )
    assert ctl.cancel()["status"] == "stopped"
    assert ["systemctl", "stop", UNIT] in runner.calls


def test_an_unreadable_zim_is_left_out_of_the_library(setup) -> None:  # type: ignore[no-untyped-def]
    ctl, runner, net, library = setup
    (library / "broken_2020-01.zim").write_bytes(b"junk")
    runner.manage_fails.add("broken_2020-01.zim")
    net.mirrors[MIRROR] = "ok"
    assert run(ctl, runner, [PATH]) == 1
    job = ctl.status()["job"]
    assert "could not be rebuilt" in job["error"] and "broken_2020-01.zim" in job["log"]
    assert (library / NAME).exists()


def test_catalogue_gives_the_library_folder_and_waits_for_downloads(
    tmp_path: Path,
) -> None:
    runner = FakeRunner()
    cat = CatalogueController(CatalogueConfig(state_dir=tmp_path), runner)
    assert cat.kiwix_library_dir() is None
    (tmp_path / "installed.json").write_text(json.dumps(
        {"kiwix": {"state": "installed", "options": {"library_dir": "/srv/kiwix"}}}
    ))  # fmt: skip
    assert cat.kiwix_library_dir() == Path("/srv/kiwix")
    from pimon.catalogue import load_items

    kiwix = load_items()["kiwix"]
    runner.active.add(UNIT)
    with pytest.raises(HelperError, match="ZIM download is running"):
        cat.remove("kiwix", kiwix.revision)


# ------------------------------------------------------------ on the hub


def test_hub_only_passes_on_files_in_the_library() -> None:
    lib = KiwixLibrary()
    lib._cached = (9e18, parse_library(FEED))  # fresh for the test
    found = asyncio.run(lib.find(["other/climbing_en_2025-12.zim"]))
    assert found[0]["title"] == "Climbing"
    with pytest.raises(HTTPException) as e:
        asyncio.run(lib.find(["other/climbing_en_2026-11.zim"]))
    assert e.value.status_code == 404


def test_one_failure_does_not_stop_the_queue(setup) -> None:  # type: ignore[no-untyped-def]
    ctl, runner, net, library = setup
    gone = "other/gone_en_2026-01.zim"
    real = net

    def opener(req: urllib.request.Request, timeout: float) -> FakeResponse:
        if "gone_en" in req.full_url:  # Kiwix took it down
            raise urllib.error.HTTPError(req.full_url, 404, "gone", {}, None)  # type: ignore[arg-type]
        return real(req, timeout)

    ctl._open = opener
    net.mirrors[MIRROR] = "ok"
    assert run(ctl, runner, [gone, PATH]) == 1
    job = ctl.status()["job"]
    assert job["done"] == [PATH] and (library / NAME).read_bytes() == BODY
    assert [f["path"] for f in job["failed"]] == [gone]
    assert job["error"].startswith("1 of 2 failed (gone_en_2026-01.zim)")
