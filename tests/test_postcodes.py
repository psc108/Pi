"""Hub: postcodes for the Map page, from a (made-up) Code-Point Open zip."""

from __future__ import annotations

import asyncio
import hashlib
import io
import zipfile
from pathlib import Path

import httpx
import pytest

from pimon.hub.auth import required_role
from pimon.mapsvc.postcodes import (
    AREA,
    DISTRICT,
    SECTOR,
    UNIT,
    Postcodes,
    build,
    parse_query,
)


def _zip(extra_rows: int = 1200) -> bytes:
    rows = [
        '"SW1A 2AA",10,530047,179951,"E92000001","","","","E09000033",""',
        '"SW1A 2AB",10,530060,179990,"E92000001","","","","E09000033",""',
        '"SW1A 1AA",10,529090,179645,"E92000001","","","","E09000033",""',
        '"AB43 1AJ",90,0,0,"S92000003","","","","",""',  # no position
        '"BAD",10,1,1,"","","","","",""',
    ]
    # Filler far away, so the file passes the "enough postcodes" check.
    rows += [
        f'"TR{i // 400 + 1} {i % 9}{chr(65 + i % 26)}{chr(65 + i // 26 % 26)}",'
        f'10,{150000 + i},{30000 + i},"","","","","",""'
        for i in range(extra_rows)
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Data/CSV/sw.csv", "\n".join(rows[:5]) + "\n")
        z.writestr("Data/CSV/tr.csv", "\n".join(rows[5:]) + "\n")
        z.writestr("Doc/metadata.txt", "RM UPDATE DATE: 20261016\n")
    return buf.getvalue()


def test_queries() -> None:
    assert parse_query("sw1a2aa") == (UNIT, "SW1A 2AA")
    assert parse_query(" SW1A  2AA ") == (UNIT, "SW1A 2AA")
    assert parse_query("B11AA") == (UNIT, "B1 1AA")
    assert parse_query("SW1A 2") == (SECTOR, "SW1A 2")
    assert parse_query("sw1a") == (DISTRICT, "SW1A")
    assert parse_query("TQ") == (AREA, "TQ")
    for bad in ["TQ 30 79", "hello", "51.5, -0.12", "", "SW1A 2AAA"]:
        assert parse_query(bad) is None, bad


def test_build_and_look_up(tmp_path: Path) -> None:
    db = tmp_path / "postcodes.db"
    info = build(_zip(), db, "2026-11")
    assert info["units"] == 1203 and info["skipped"] == 2
    assert info["royal_mail_date"] == "20261016"
    pc = Postcodes(db)
    st = pc.status()
    assert st["loaded"] and st["version"] == "2026-11" and st["units"] == 1203

    assert pc.find("sw1a 2aa") == {
        "label": "SW1A 2AA", "e": 530047, "n": 179951, "units": 1, "level": "unit"
    }  # fmt: skip
    sector = pc.find("SW1A 2")
    assert sector and sector["units"] == 2 and sector["e"] == 530054
    assert pc.find("SW1A")["units"] == 3  # type: ignore[index]
    assert pc.find("ZZ9 9ZZ") is None

    near = pc.nearest(530050, 179960)
    assert near and near["label"] == "SW1A 2AA" and near["metres"] < 10
    assert pc.nearest(400000, 900000) is None  # nothing within 16 km

    box = pc.within(UNIT, 529000, 179000, 531000, 181000)
    assert sorted(p[0] for p in box["points"]) == ["SW1A 1AA", "SW1A 2AA", "SW1A 2AB"]
    assert not box["more"]
    assert [p[0] for p in pc.within(DISTRICT, 529000, 179000, 531000, 181000)
            ["points"]] == ["SW1A"]  # fmt: skip


def test_not_a_code_point_zip(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("other.txt", "x")
    with pytest.raises(ValueError):
        build(buf.getvalue(), tmp_path / "p.db", "x")
    with pytest.raises(ValueError):
        build(b"not a zip", tmp_path / "p.db", "x")
    assert not (tmp_path / "p.db").exists()


def _os(
    data: bytes, md5: str | None = None, url: str | None = None
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/downloads/v1/products/CodePointOpen":
            return httpx.Response(
                200, json={"id": "CodePointOpen", "version": "2026-11"}
            )
        if path == "/downloads/v1/products/CodePointOpen/downloads":
            if "redirect" in request.url.params:
                return httpx.Response(200, content=data)
            return httpx.Response(
                200,
                json=[
                    {"format": "GeoPackage", "area": "GB", "size": 1,
                     "url": "https://api.os.uk/x", "md5": ""},
                    {"format": "CSV", "area": "GB", "size": len(data),
                     "md5": md5 or hashlib.md5(data).hexdigest(),
                     "url": url or "https://api.os.uk/downloads/v1/products/"
                     "CodePointOpen/downloads?area=GB&format=CSV&redirect"},
                ],
            )  # fmt: skip
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _fetch(pc: Postcodes) -> None:
    async def run() -> None:
        pc.start_update()
        assert pc._task is not None
        await pc._task

    asyncio.run(run())


def test_fetch_from_os(tmp_path: Path) -> None:
    data = _zip()
    pc = Postcodes(tmp_path / "postcodes.db", transport=_os(data))
    _fetch(pc)
    st = pc.status()
    assert st["error"] == "" and st["loaded"] and st["version"] == "2026-11"
    assert not st["updating"]


@pytest.mark.parametrize(
    ("md5", "url", "why"),
    [
        ("0" * 32, None, "checksum"),
        (None, "http://elsewhere.example/codepo.zip", "no GB CSV"),
    ],
)
def test_fetch_refuses_bad_downloads(
    tmp_path: Path, md5: str | None, url: str | None, why: str
) -> None:
    pc = Postcodes(tmp_path / "postcodes.db", transport=_os(_zip(), md5, url))
    _fetch(pc)
    st = pc.status()
    assert why in st["error"] and not st["loaded"]


def test_only_admins_fetch() -> None:
    assert required_role("GET", "/api/maps/postcodes/within") == "viewer"
    assert required_role("POST", "/api/maps/postcodes/update") == "admin"
