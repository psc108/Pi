"""Hub: LoRa networks for the Map page, from (made-up) public map answers."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from pimon.hub.auth import required_role
from pimon.mapsvc.mesh import (
    Mesh,
    lorawan_rows,
    meshcore_rows,
    meshtastic_rows,
    precision_m,
    store,
)

UK = (49.4, -14.9, 61.2, 2.7)
NOW = time.time()
RECENT = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 3600))
OLD = "2024-01-01T00:00:00Z"

LIAM = {
    "nodes": [
        {"node_id": "1001", "node_id_hex": "!000003e9", "long_name": "Westminster",
         "short_name": "WM", "role_name": "ROUTER", "hardware_model_name": "RAK4631",
         "latitude": 515007000, "longitude": -1246000, "position_precision": 13,
         "battery_level": 101, "updated_at": RECENT,
         "neighbours": [{"node_id": 1002, "snr": -7.5}, {"node_id": 9999, "snr": 3}]},
        {"node_id": "1002", "long_name": "Lambeth", "short_name": "LB",
         "latitude": 514950000, "longitude": -1150000, "updated_at": OLD},
        {"node_id": "1003", "long_name": "Paris", "latitude": 488566000,
         "longitude": 23522000, "updated_at": RECENT},
        {"node_id": "1004", "long_name": "No position", "latitude": None},
    ]
}  # fmt: skip
MESHMAP = {
    "1002": {"longName": "Lambeth", "shortName": "LB", "hwModel": "HELTEC_V3",
             "fwVersion": "2.6.1", "latitude": 514950000, "longitude": -1150000,
             "seenBy": {"msh/EU_868/2/e/LongFast/!1": NOW - 60}},
    "1005": {"longName": "Leeds", "shortName": "LD", "role": "CLIENT",
             "latitude": 538008000, "longitude": -15491000, "precision": 32,
             "seenBy": {"x": NOW - 120}},
}  # fmt: skip
MESHCORE = [
    {"public_key": "ab" * 32, "type": 2, "adv_name": "Hill repeater",
     "adv_lat": 51.51, "adv_lon": -0.13, "last_advert": RECENT,
     "params": {"freq": 869.525, "bw": 250, "sf": 11, "cr": 5}},
    {"public_key": "cd" * 32, "type": 1, "adv_name": "Nowhere",
     "adv_lat": 0, "adv_lon": 0, "last_advert": RECENT},
]  # fmt: skip
GATEWAYS = [
    {"netID": "000013", "tenantID": "ttn", "id": "eui-1", "eui": "A1",
     "updatedAt": OLD, "online": True, "antennaCount": 1,
     "location": {"latitude": 51.52, "longitude": -0.12, "altitude": 30}},
    {"netID": "000013", "tenantID": "ttnv2", "id": "eui-2", "updatedAt": OLD,
     "online": False, "location": {"latitude": 51.53, "longitude": -0.11}},
]  # fmt: skip


def test_parsing() -> None:
    mt = {r[0]: r for r in meshtastic_rows(LIAM, MESHMAP, UK)}
    assert set(mt) == {"mt:1001", "mt:1002", "mt:1005"}  # Paris, no position: out
    info = json.loads(mt["mt:1002"][7])
    assert info["via"] == ["meshtastic.liamcottle.net", "meshmap.net"]
    assert info["hardware"] == "HELTEC_V3"  # filled in from meshmap.net
    assert mt["mt:1002"][6] == pytest.approx(NOW - 60)  # meshmap heard it later
    w = json.loads(mt["mt:1001"][7])
    assert w["precision_m"] == 2914 and w["links"][0] == {"to": "mt:1002", "snr": -7.5}
    assert json.loads(mt["mt:1005"][7])["hex"] == "!000003ed"

    mc = meshcore_rows(MESHCORE, UK)
    assert [r[5] for r in mc] == ["Hill repeater"]
    assert '"Repeater"' in mc[0][7]

    gw = lorawan_rows(GATEWAYS, UK)
    assert [(r[0], r[8]) for r in gw] == [
        ("gw:000013/ttn/eui-1", "online"),
        ("gw:000013/ttnv2/eui-2", "offline"),
    ]
    assert precision_m(32) is None and precision_m(16) == 364


def _stocked(tmp_path: Path) -> Mesh:
    db = tmp_path / "mesh.db"
    store(
        db, UK, "meshtastic", "liamcottle+meshmap", meshtastic_rows(LIAM, MESHMAP, UK)
    )
    store(db, UK, "meshcore", "meshcore", meshcore_rows(MESHCORE, UK))
    store(db, UK, "lorawan", "packetbroker", lorawan_rows(GATEWAYS, UK))
    return Mesh(db)


def test_lookups(tmp_path: Path) -> None:
    m = _stocked(tmp_path)
    st = m.status()
    assert st["loaded"] and st["totals"] == {"meshtastic": 3, "meshcore": 1,
                                             "lorawan": 2}  # fmt: skip
    london = (51.4, -0.3, 51.6, 0.0)
    every = m.within(["meshtastic", "meshcore", "lorawan"], *london, None)
    assert len(every["nodes"]) == 5 and not every["more"]
    # Heard in the last day: the old offline gateway goes, the online one stays.
    day = m.within(["meshtastic", "lorawan"], *london, NOW - 86400)
    assert sorted(n["id"] for n in day["nodes"]) == [
        "gw:000013/ttn/eui-1", "mt:1001", "mt:1002"
    ]  # fmt: skip
    assert m.within([], *london, None)["nodes"] == []
    assert m.node("mt:1001")["info"]["role"] == "ROUTER"
    assert m.node("mt:nope") is None
    nets = ["meshtastic", "meshcore", "lorawan"]
    near = m.nearby(51.5007, -0.1246, nets)
    assert [n["net"] for n in near] == ["meshtastic", "meshcore", "lorawan"]
    assert near[0]["metres"] < 1
    assert [n["net"] for n in m.nearby(51.5007, -0.1246, ["lorawan"])] == ["lorawan"]
    assert m.nearby(51.5007, -0.1246, []) == []
    # Lately, only the online gateway: the offline one was last updated in 2024.
    recent = m.nearby(51.53, -0.11, ["lorawan"], NOW - 86400)
    assert [n["id"] for n in recent] == ["gw:000013/ttn/eui-1"]


def test_a_fetch_replaces_only_public_nodes_of_its_network(tmp_path: Path) -> None:
    m = _stocked(tmp_path)
    # A node heard by one of the fleet's own radios (not built yet) stays put.
    conn = sqlite3.connect(m.path)
    with conn:
        conn.execute(
            "INSERT INTO node VALUES ('mt:2000', 'meshtastic', 'radio:pi-lora', "
            "51.5, -0.12, 'Mine', NULL, '{}', '')"
        )
    conn.close()
    store(m.path, UK, "meshtastic", "meshmap", meshtastic_rows(None, MESHMAP, UK))
    ids = {n["id"] for n in m.within(["meshtastic", "meshcore"], *UK, None)["nodes"]}
    assert ids == {"mt:1002", "mt:1005", "mt:2000", "mc:" + "ab" * 32}


def _transport(fail: set[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["user-agent"] == "pimon-map/1"
        host = request.url.host
        if host in fail:
            return httpx.Response(503, text="down")
        if host == "meshtastic.liamcottle.net":
            return httpx.Response(200, json=LIAM)
        if host == "meshmap.net":
            return httpx.Response(200, json=MESHMAP)
        if host == "map.meshcore.io":
            return httpx.Response(200, json=MESHCORE)
        if host == "mapper.packetbroker.net":
            q = request.url.params
            assert float(q["distanceWithin[distance]"]) > 800_000
            return httpx.Response(200, json=GATEWAYS)
        raise AssertionError(f"unexpected {request.url}")

    return httpx.MockTransport(handler)


def _fetch(m: Mesh, bbox: tuple[float, float, float, float] = UK) -> None:
    async def run() -> None:
        m.start_update(bbox)
        assert m._task is not None
        await m._task

    asyncio.run(run())


def test_fetch(tmp_path: Path) -> None:
    m = Mesh(tmp_path / "mesh.db", transport=_transport(set()))
    _fetch(m)
    st = m.status()
    assert st["errors"] == {} and not st["updating"]
    assert st["totals"] == {"meshtastic": 3, "meshcore": 1, "lorawan": 2}
    assert {f["source"] for f in st["fetches"]} == {
        "liamcottle+meshmap", "meshcore", "packetbroker"
    }  # fmt: skip


def test_one_source_down_keeps_the_rest(tmp_path: Path) -> None:
    m = _stocked(tmp_path)
    m._transport = _transport({"meshtastic.liamcottle.net", "map.meshcore.io"})
    _fetch(m)
    st = m.status()
    assert set(st["errors"]) == {"liamcottle", "meshcore"}
    assert "HTTP 503" in st["errors"]["meshcore"]
    # Meshtastic came from meshmap.net alone; MeshCore kept what it had.
    assert st["totals"] == {"meshtastic": 2, "meshcore": 1, "lorawan": 2}


def test_areas_are_checked(tmp_path: Path) -> None:
    m = Mesh(tmp_path / "mesh.db")
    for bad in [(10, 0, 5, 1), (30, -20, 70, 40)]:
        with pytest.raises(HTTPException):
            m.start_update(bad)
    assert not m.updating
    with pytest.raises(HTTPException):
        m.within(["meshtastic"], *UK, None)  # nothing fetched yet


def test_only_admins_fetch() -> None:
    assert required_role("GET", "/api/maps/mesh/within") == "viewer"
    assert required_role("POST", "/api/maps/mesh/update") == "admin"
