"""Hub: the Map page's relay to kiwix-serve, place search, and the relay of
markers and layers to the map Pi."""

from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pimon.hub.app import create_app
from pimon.hub.auth import hash_password, required_role
from pimon.hub.config import HubConfig
from pimon.hub.maphost import NO_MAP
from pimon.hub.maps import parse_maps, parse_place
from pimon.mapsvc.app import create_map_app

PW = "correct horse battery"
BOOK = "maps_en_united-kingdom_2026-06"

FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>United Kingdom</title><updated>2026-06-12T00:00:00Z</updated>
    <summary>Full map, including roads and landmarks</summary>
    <name>maps_en_united-kingdom</name>
    <link type="text/html" href="/content/{BOOK}" />
  </entry>
  <entry>
    <title>Wikipedia</title><updated>2026-05-01T00:00:00Z</updated>
    <link type="text/html" href="/content/wikipedia_en_all_maxi_2026-05" />
  </entry>
</feed>""".encode()

PLACE = """<html><head><title>Barton, Cambridgeshire</title>
<meta http-equiv="refresh"
 content="0;URL='../index.html#lat=52.18894&lon=0.05843&zoom=12'" />
</head></html>"""

DISAMBIG = """<html><head><title>Newport - Disambiguation</title></head><body>
<a href="../index.html#lat=51.58333&lon=-3.0&zoom=8" class="place-item">
 <div class="place-label">Newport</div></a>
<a href="../index.html#lat=50.69129&lon=-1.30915&zoom=10" class="place-item">
 <div class="place-label">Newport, Isle of Wight</div></a>
</body></html>"""


def _cfg(tmp_path: Path) -> HubConfig:
    (tmp_path / "pi1.token").write_text("t" * 40)
    (tmp_path / "pi1.admin").write_text("a" * 40)
    (tmp_path / "pi1.token").chmod(0o600)
    (tmp_path / "pi1.admin").chmod(0o600)
    return HubConfig.model_validate(
        {
            "database": str(tmp_path / "db" / "hub.db"),
            "image_store": str(tmp_path / "store"),
            "auth": {"username": "admin", "password_hash": hash_password(PW)},
            "nodes": [{"name": "pi1", "url": "http://pi1:9101",
                       "token_file": str(tmp_path / "pi1.token"),
                       "admin_token_file": str(tmp_path / "pi1.admin")}],
        }
    )  # fmt: skip


def _auth() -> dict[str, str]:
    cred = base64.b64encode(f"admin:{PW}".encode()).decode()
    return {"Authorization": f"Basic {cred}", "X-Pimon-Request": "1"}


class Pi:
    """The agent on 9101 and kiwix-serve on 8090 of one Pi."""

    def __init__(self, map_dir: Path | None = None) -> None:
        self.kiwix = "installed"
        self.seen: list[str] = []
        # The map service, as the agent would relay to it.
        self.map: TestClient | None = None
        if map_dir is not None:
            map_dir.mkdir(parents=True, exist_ok=True)
            self.map = TestClient(create_map_app(map_dir))
        self.map_headers: list[dict[str, str]] = []

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url
            if url.port == 9101:
                if url.path == "/api/v1/metrics":
                    return httpx.Response(200, json={"timestamp": time.time()})
                if url.path == "/api/v1/info":
                    return httpx.Response(200, json={"model": "Pi 4"})
                if url.path == "/api/v1/catalogue":
                    items = {"kiwix": {"state": self.kiwix}}
                    if self.map is not None:
                        items["map"] = {"state": "installed"}
                    return httpx.Response(200, json={"installed": items})
                if url.path.startswith("/api/v1/map/") and self.map is not None:
                    self.map_headers.append(dict(request.headers))
                    raw = url.raw_path.decode().removeprefix("/api/v1/map")
                    r = self.map.request(
                        request.method, raw, content=request.content,
                        headers={k: v for k, v in request.headers.items()
                                 if k in ("content-type", "x-pimon-user")},
                    )  # fmt: skip
                    if r.is_error:  # as the agent passes errors on
                        return httpx.Response(
                            r.status_code,
                            json={"detail": {"code": "map",
                                             "message": str(r.json()["detail"])}},
                        )  # fmt: skip
                    return httpx.Response(
                        r.status_code,
                        content=r.content,
                        headers={"content-type": "application/json"},
                    )
                return httpx.Response(404)
            assert url.host == "pi1" and url.port == 8090
            self.seen.append(url.path)
            if url.path == "/catalog/v2/entries":
                return httpx.Response(200, content=FEED)
            if url.path == "/suggest":
                return httpx.Response(
                    200,
                    json=[
                        {"value": "Newport", "kind": "path",
                         "path": "search/Newport (disambiguation)"},
                        {"value": "Barton", "kind": "path",
                         "path": "search/Barton, Cambridgeshire"},
                        {"value": "x", "kind": "pattern"},
                    ],
                )  # fmt: skip
            base = f"/content/{BOOK}/"
            if url.path == base + "search/Newport (disambiguation)":
                return httpx.Response(200, text=DISAMBIG)
            if url.path == base + "search/Barton, Cambridgeshire":
                return httpx.Response(200, text=PLACE)
            if url.path == base + "tiles/5/15/10.pbf":
                return httpx.Response(
                    200,
                    content=b"\x1a\x02tile",
                    headers={"content-type": "application/x-protobuf",
                             "set-cookie": "x=1", "etag": '"abc"'},
                )  # fmt: skip
            if url.path == base + "fonts/Noto Sans Bold/0-255.pbf":
                return httpx.Response(200, content=b"glyphs")
            return httpx.Response(404)

        return httpx.MockTransport(handler)


@pytest.fixture
def hub(tmp_path: Path) -> Any:
    pi = Pi(tmp_path / "map")
    app = create_app(_cfg(tmp_path), transport=pi.transport())
    with TestClient(app) as c:
        c.headers.update(_auth())
        for _ in range(50):  # wait for the first poll to mark pi1 online
            if app.state.poller.nodes["pi1"].online:
                break
            time.sleep(0.05)
        yield c, pi


def test_feed_lists_only_maps() -> None:
    maps = parse_maps(FEED)
    assert maps == [
        {
            "book": BOOK,
            "title": "United Kingdom",
            "summary": "Full map, including roads and landmarks",
            "date": "2026-06-12",
        }
    ]


def test_gazetteer_pages_give_places() -> None:
    assert parse_place(PLACE, "x") == [
        {"label": "Barton, Cambridgeshire", "lat": 52.18894, "lon": 0.05843,
         "zoom": 12}
    ]  # fmt: skip
    assert [p["label"] for p in parse_place(DISAMBIG, "x")] == [
        "Newport",
        "Newport, Isle of Wight",
    ]
    assert parse_place("<title>x</title>#lat=95&lon=0&zoom=3", "x") == []


def test_maps_on_pis_with_kiwix_are_listed(hub: Any) -> None:
    c, pi = hub
    maps = c.get("/api/maps").json()["maps"]
    assert [(m["node"], m["book"]) for m in maps] == [("pi1", BOOK)]


def test_no_kiwix_no_maps(hub: Any) -> None:
    c, pi = hub
    pi.kiwix = "failed"
    assert c.get("/api/maps").json()["maps"] == []


def test_relay_passes_on_map_files_only(hub: Any) -> None:
    c, pi = hub
    r = c.get(f"/api/maps/pi1/{BOOK}/c/tiles/5/15/10.pbf")
    assert r.status_code == 200 and r.content == b"\x1a\x02tile"
    assert r.headers["content-type"] == "application/x-protobuf"
    assert r.headers["etag"] == '"abc"'
    assert "immutable" in r.headers["cache-control"]
    assert "set-cookie" not in r.headers
    r = c.get(f"/api/maps/pi1/{BOOK}/c/fonts/Noto%20Sans%20Bold/0-255.pbf")
    assert r.status_code == 200 and r.content == b"glyphs"
    assert c.get(f"/api/maps/pi1/{BOOK}/c/tiles/9/9/9.pbf").status_code == 404

    pi.seen.clear()
    for bad in [
        f"/api/maps/pi1/{BOOK}/c/%2e%2e/%2e%2e/catalog/v2/entries",
        f"/api/maps/pi1/{BOOK}/c/.hidden",
        f"/api/maps/pi1/{BOOK}/c/a/../../x",
        "/api/maps/pi1/wikipedia_en_all_maxi_2026-05/c/index.html",
        f"/api/maps/pi2/{BOOK}/c/planet",
    ]:
        assert c.get(bad).status_code == 404, bad
    assert not [p for p in pi.seen if p.startswith("/content/")]


def test_search_resolves_places(hub: Any) -> None:
    c, _ = hub
    places = c.get(f"/api/maps/pi1/{BOOK}/search", params={"q": "New"}).json()
    assert [p["label"] for p in places["places"]] == [
        "Newport",
        "Newport, Isle of Wight",
        "Barton, Cambridgeshire",
    ]
    assert c.get(f"/api/maps/pi1/{BOOK}/search", params={"q": " "}).status_code == 422


def test_markers(hub: Any) -> None:
    c, pi = hub
    r = c.post(
        "/api/maps/markers",
        json={"lat": 51.5, "lon": -0.12, "label": " Camp ", "note": "water here"},
    )
    assert r.status_code == 200
    mid = r.json()["id"]
    [m] = c.get("/api/maps/markers").json()["markers"]
    assert (m["label"], m["note"], m["created_by"]) == ("Camp", "water here", "admin")
    assert pi.map_headers[0]["x-pimon-user"] == "admin"
    for bad in [
        {"lat": 91, "lon": 0, "label": "x"},
        {"lat": 0, "lon": 0, "label": ""},
        {"lat": 0, "lon": 0, "label": "a\x07b"},
    ]:
        assert c.post("/api/maps/markers", json=bad).status_code == 422
    no_csrf = {"X-Pimon-Request": ""}
    assert c.delete(f"/api/maps/markers/{mid}", headers=no_csrf).status_code == 403
    assert c.delete(f"/api/maps/markers/{mid}").status_code == 200
    assert c.delete(f"/api/maps/markers/{mid}").status_code == 404
    assert c.get("/api/maps/markers").json()["markers"] == []
    audit = [a["action"] for a in c.get("/api/audit").json()["entries"]]
    assert "add marker 'Camp'" in audit and "delete marker 'Camp'" in audit


def test_layers_are_relayed_to_the_map_pi(hub: Any) -> None:
    c, _ = hub
    r = c.get("/api/maps/postcodes/find", params={"q": "SW1A 2AA"})
    assert r.status_code == 404 and "map Pi" in r.json()["detail"]
    assert c.get("/api/maps/roadside/within", params={"kinds": "nope", "s": 0,
                 "w": 0, "n": 1, "e": 1}).status_code == 422  # fmt: skip
    assert c.get("/api/maps/mesh").json()["loaded"] is False
    assert c.get("/api/maps/mesh/node/lw:a%2Fb%2Fc").status_code == 404
    host = c.get("/api/maps/host").json()
    assert (host["node"], host["hosts"]) == ("pi1", ["pi1"])
    assert host["info"]["markers"] == 0


def test_without_a_map_pi_layers_say_how_to_get_one(tmp_path: Path) -> None:
    pi = Pi()
    app = create_app(_cfg(tmp_path), transport=pi.transport())
    with TestClient(app) as c:
        c.headers.update(_auth())
        r = c.get("/api/maps/markers")
        assert r.status_code == 409 and r.json()["detail"] == NO_MAP
        # The base map still works without it.
        assert c.get("/api/maps").json()["maps"]


def test_roles() -> None:
    assert required_role("GET", f"/api/maps/pi1/{BOOK}/c/planet") == "viewer"
    assert required_role("GET", "/api/maps/markers") == "viewer"
    assert required_role("POST", "/api/maps/markers") == "operator"
    assert required_role("DELETE", "/api/maps/markers/3") == "operator"
    assert required_role("POST", "/api/maps/markersx") == "admin"
