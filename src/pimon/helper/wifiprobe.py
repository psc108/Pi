"""Active device probe: identify a device by joining its (open) network and
asking it directly — the HTTP banner on its gateway, its UPnP/SSDP device
description, and mDNS/Bonjour service records.

This is the opposite of monitor mode: it transmits (association, DHCP, then
the queries here), so the controller only runs it on an explicit, confirmed
request and only for an open network. This module holds the pure parsing and
the collection orchestration; the network and nmcli calls are injected, so it
is fully testable without a radio.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # noqa: S405 - parsing a device's own XML
from collections.abc import Callable, Iterable
from typing import Any

# What a UPnP device description can tell us, by local tag name.
_UPNP_FIELDS = (
    ("friendlyName", "friendly_name"),
    ("manufacturer", "manufacturer"),
    ("modelName", "model_name"),
    ("modelNumber", "model_number"),
    ("modelDescription", "model_description"),
    ("deviceType", "device_type"),
    ("serialNumber", "serial"),
)


def html_title(text: str) -> str | None:
    """The <title> of an HTML page, trimmed; None if there isn't one."""
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    if not m:
        return None
    title = re.sub(r"\s+", " ", m.group(1)).strip()
    return title[:200] or None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_upnp(xml: bytes) -> dict[str, Any] | None:
    """A UPnP root device description → the identity fields it carries."""
    try:
        root = ET.fromstring(xml)  # noqa: S314 - the device's own description
    except ET.ParseError:
        return None
    # The first <device> element (ignoring XML namespaces).
    dev = next((e for e in root.iter() if _local(e.tag) == "device"), None)
    if dev is None:
        return None
    found: dict[str, str] = {}
    for child in dev.iter():
        name = _local(child.tag)
        text = (child.text or "").strip()
        if not text:
            continue
        for xml_name, key in _UPNP_FIELDS:
            if name == xml_name and key not in found:
                found[key] = text[:200]
    return found or None


def parse_mdns(text: str) -> list[dict[str, str]]:
    """`avahi-browse -ptr` resolved (`=`) records → service name, type and any
    model hint in the TXT data. De-duplicated, newest wins."""
    seen: dict[tuple[str, str], dict[str, str]] = {}
    for line in text.splitlines():
        if not line.startswith("="):
            continue
        f = line.split(";")
        if len(f) < 6:
            continue
        name, stype = f[3], f[4]
        rec = {"name": name, "type": stype}
        txt = ";".join(f[9:]) if len(f) > 9 else ""
        m = re.search(r'\b(?:md|model|usb_MDL|ty)=([^";]+)', txt)
        if m:
            rec["model"] = m.group(1).strip()[:120]
        seen[(name, stype)] = rec
    return list(seen.values())


def collect(
    gateway: str | None,
    *,
    fetch_http: Callable[[str], dict[str, Any] | None],
    discover_ssdp: Callable[[], Iterable[str]],
    fetch_url: Callable[[str], bytes | None],
    browse_mdns: Callable[[], str | None],
    max_upnp: int = 6,
) -> dict[str, Any]:
    """Gather what a device will tell us about itself. Each source is best
    effort and independent; one failing never sinks the others."""
    out: dict[str, Any] = {"http": None, "upnp": [], "mdns": []}
    if gateway:
        out["http"] = fetch_http(gateway)
    locations: list[str] = []
    for loc in discover_ssdp():
        if loc not in locations:
            locations.append(loc)
        if len(locations) >= max_upnp:
            break
    for loc in locations:
        xml = fetch_url(loc)
        desc = parse_upnp(xml) if xml else None
        if desc:
            desc["location"] = loc
            out["upnp"].append(desc)
    mdns_out = browse_mdns()
    if mdns_out:
        out["mdns"] = parse_mdns(mdns_out)
    return out
