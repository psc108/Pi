"""Hub: traffic lights and cameras for the Map page, from (made-up) Overpass data."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from pimon.hub.auth import required_role
from pimon.mapsvc.roadside import Roadside, classify, store

UK = (49.4, -14.9, 61.2, 2.7)


def _node(i: int, lat: float, lon: float, **tags: str) -> dict[str, Any]:
    return {"type": "node", "id": i, "lat": lat, "lon": lon, "tags": tags}


def _rel(i: int, device: int, **tags: str) -> dict[str, Any]:
    return {
        "type": "relation",
        "id": i,
        "members": [
            {"type": "node", "ref": device, "role": "device"},
            {"type": "node", "ref": 999, "role": "from"},
        ],
        "tags": {"type": "enforcement", **tags},
    }


ELEMENTS = [
    _node(1, 51.5035, -0.1262, highway="traffic_signals", crossing="marked"),
    _node(2, 51.5, -0.12, highway="speed_camera", maxspeed="30 mph"),
    _node(3, 51.6, -3.0, **{"man_made": "surveillance",
                             "surveillance:type": "ALPR"}),  # fmt: skip
    _node(4, 51.5034, -0.1277, man_made="surveillance", fixme="x"),
    _node(5, 51.7, -3.1, **{"man_made": "surveillance",
                             "surveillance:type": "guard"}),  # fmt: skip
    _node(6, 52.0, -1.0, highway="speed_camera"),
    _node(7, 52.1, -1.1),  # an untagged device node of an average-speed section
    _node(8, 52.2, -1.2, highway="speed_camera", maxspeed="40 mph"),
    _rel(100, 6, enforcement="maxspeed", maxspeed="50 mph"),
    _rel(101, 7, enforcement="average_speed", maxspeed="60 mph"),
    _rel(102, 8, enforcement="traffic_signals"),
]


def test_classify() -> None:
    got = {i: (k, json.loads(t)) for i, k, _, _, t in classify(ELEMENTS)}
    signals = {"highway": "traffic_signals", "crossing": "marked"}
    assert got["n1"] == ("traffic_signals", signals)
    assert got["n2"][0] == "speed_camera" and got["n2"][1]["maxspeed"] == "30 mph"
    assert got["n3"][0] == "anpr"
    assert got["n4"][0] == "cctv" and "fixme" not in got["n4"][1]
    assert "n5" not in got  # a guard, not a camera
    assert got["n6"][1]["maxspeed"] == "50 mph"  # from its relation
    assert got["n7"][0] == "speed_camera"
    assert got["n7"][1]["enforcement"] == "average_speed"
    assert got["n8"][0] == "red_light_camera"
    assert got["n8"][1]["also"] == "speed camera"


def test_store_replaces_only_inside_the_area(tmp_path: Path) -> None:
    db = tmp_path / "roadside.db"
    osm3s = {"timestamp_osm_base": "2026-12-18T16:37:21Z"}
    counts = store(db, UK, {"elements": ELEMENTS, "osm3s": osm3s})
    assert counts == {"traffic_signals": 1, "speed_camera": 3,
                      "red_light_camera": 1, "anpr": 1, "cctv": 1}  # fmt: skip
    # Fetching a small area around London again: London's are replaced, the
    # rest are kept.
    london = (51.4, -0.3, 51.6, 0.0)
    store(db, london, {"elements": [_node(1, 51.5035, -0.1262,
                                          highway="traffic_signals")]})  # fmt: skip
    rs = Roadside(db)
    st = rs.status()
    assert st["loaded"] and len(st["areas"]) == 2
    assert st["areas"][0]["osm_base"] == "2026-12-18T16:37:21Z"
    # n2 (London) went with the re-fetch; n6, n7 elsewhere stay.
    assert st["totals"]["cctv"] == 0 and st["totals"]["speed_camera"] == 2

    w = rs.within(["traffic_signals", "speed_camera"], 51.4, -0.3, 51.6, 0.0)
    assert [f["id"] for f in w["features"]] == ["n1"]
    assert rs.within([], 0, 0, 1, 1) == {"features": [], "more": False}

    near = rs.nearby(51.5035, -0.1277)
    assert [(f["kind"], round(f["metres"])) for f in near] == [("traffic_signals", 104)]
    assert rs.nearby(10, 10) == []


def _overpass(*answers: tuple[int, Any]) -> httpx.MockTransport:
    """Each server in turn gives the next (status, body); a str body is HTML."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["user-agent"] == "pimon-map/1"
        assert b"bbox%3A49.4%2C-14.9%2C61.2%2C2.7" in request.content
        asked.append(request.url.host)
        status, body = answers[min(len(asked), len(answers)) - 1]
        if isinstance(body, str):
            return httpx.Response(status, text=body,
                                  headers={"content-type": "text/html"})  # fmt: skip
        return httpx.Response(status, json=body)

    transport = httpx.MockTransport(handler)
    transport.asked = asked  # type: ignore[attr-defined]
    return transport


def _fetch(rs: Roadside, bbox: tuple[float, float, float, float] = UK) -> None:
    async def run() -> None:
        rs.start_update(bbox)
        assert rs._task is not None
        await rs._task

    asyncio.run(run())


GOOD = {"elements": ELEMENTS, "osm3s": {"timestamp_osm_base": "2026-12-18T00:00:00Z"}}
HTML_ERROR = "<html><p><strong>Error</strong>: runtime error: open64</p></html>"


def test_fetch_from_overpass(tmp_path: Path) -> None:
    transport = _overpass((200, GOOD))
    rs = Roadside(tmp_path / "roadside.db", transport=transport)
    _fetch(rs)
    st = rs.status()
    assert st["error"] == "" and st["totals"]["speed_camera"] == 3
    assert transport.asked == ["overpass-api.de"]  # type: ignore[attr-defined]


def test_a_busy_server_falls_back_to_the_next(tmp_path: Path) -> None:
    transport = _overpass((502, None), (200, HTML_ERROR), (200, GOOD))
    rs = Roadside(tmp_path / "roadside.db", transport=transport)
    _fetch(rs)
    assert rs.status()["error"] == "" and rs.status()["loaded"]
    assert transport.asked == [  # type: ignore[attr-defined]
        "overpass-api.de",
        "overpass.private.coffee",
        "overpass.kumi.systems",
    ]


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ((429, None), "HTTP 429"),
        ((200, HTML_ERROR), "error page"),
        ((200, {"elements": [], "remark": "runtime error: Query timed out"}),
         "timed out"),
        ((200, {"nope": 1}), "expected JSON"),
    ],
)  # fmt: skip
def test_fetch_failures_are_reported(
    tmp_path: Path, answer: tuple[int, Any], why: str
) -> None:
    rs = Roadside(tmp_path / "roadside.db", transport=_overpass(answer))
    _fetch(rs)
    st = rs.status()
    assert why in st["error"] and "try again later" in st["error"]
    assert "overpass.kumi.systems" in st["error"]
    assert not st["loaded"] and not st["updating"]


def test_areas_are_checked(tmp_path: Path) -> None:
    rs = Roadside(tmp_path / "roadside.db")
    for bad in [(10, 0, 5, 1), (30, -20, 70, 40)]:  # backwards; a continent
        with pytest.raises(HTTPException):
            rs.start_update(bad)
    assert not rs.updating


def test_only_admins_fetch() -> None:
    assert required_role("GET", "/api/maps/roadside/within") == "viewer"
    assert required_role("POST", "/api/maps/roadside/update") == "admin"
