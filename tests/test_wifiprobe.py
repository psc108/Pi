from __future__ import annotations

from pimon.helper import wifiprobe


def test_parse_upnp_pulls_identity_fields() -> None:
    xml = (
        b"<root xmlns='urn:schemas-upnp-org:device-1-0'><device>"
        b"<deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType>"
        b"<friendlyName>Ring Video Doorbell</friendlyName>"
        b"<manufacturer>Ring LLC</manufacturer>"
        b"<modelName>8VR1S7</modelName><modelNumber>2nd Gen</modelNumber>"
        b"</device></root>"
    )
    d = wifiprobe.parse_upnp(xml)
    assert d is not None
    assert d["friendly_name"] == "Ring Video Doorbell"
    assert d["manufacturer"] == "Ring LLC" and d["model_name"] == "8VR1S7"
    assert d["model_number"] == "2nd Gen"


def test_parse_upnp_handles_junk() -> None:
    assert wifiprobe.parse_upnp(b"not xml") is None
    assert wifiprobe.parse_upnp(b"<root></root>") is None


def test_html_title() -> None:
    assert (
        wifiprobe.html_title("<html><head><TITLE> My Cam\n UI </TITLE>") == "My Cam UI"
    )
    assert wifiprobe.html_title("<html>no title</html>") is None


def test_parse_mdns_resolved_records() -> None:
    text = (
        "+;wlan0;IPv4;Printer;_ipp._tcp;local\n"
        "=;wlan0;IPv4;Living Room;_airplay._tcp;local;host.local;"
        '192.168.4.5;7000;"model=AppleTV6,2" "srcvers=1"\n'
        "=;wlan0;IPv4;Printer;_ipp._tcp;local;p.local;192.168.4.9;631;"
        '"ty=HP LaserJet"\n'
    )
    out = wifiprobe.parse_mdns(text)
    by = {(r["name"], r["type"]): r for r in out}
    assert by[("Living Room", "_airplay._tcp")]["model"] == "AppleTV6,2"
    assert by[("Printer", "_ipp._tcp")]["model"] == "HP LaserJet"


def test_collect_orchestrates_sources() -> None:
    out = wifiprobe.collect(
        "192.168.4.1",
        fetch_http=lambda ip: {"server": "lighttpd"},
        discover_ssdp=lambda: ["http://192.168.4.1/d.xml", "http://192.168.4.1/d.xml"],
        fetch_url=lambda u: b"<root><device><modelName>X</modelName></device></root>",
        browse_mdns=lambda: None,
    )
    assert out["http"] == {"server": "lighttpd"}
    assert len(out["upnp"]) == 1 and out["upnp"][0]["model_name"] == "X"
    assert out["upnp"][0]["location"] == "http://192.168.4.1/d.xml"
    assert out["mdns"] == []
