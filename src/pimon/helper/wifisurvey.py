"""Channel survey: what a radio can hear on every channel, and which channel
to use for each role.

A survey merges several full scans (`iw dev <if> scan`: each one visits every
channel the regulatory domain allows, passively where it must), because a
single scan routinely misses networks whose beacon fell between dwells. It
adds `iw dev <if> survey dump` for how busy each channel's airtime is.

Recommendations:

* monitor: the channel with the most networks on it (most to capture).
* access point: the usable channel with the least interference. Every
  network whose occupied bandwidth overlaps the AP's counts, weighted by how
  loud it is here, plus the channel's measured busy time. On 2.4 GHz only
  1, 6 and 11 are considered (the channels that don't overlap each other);
  on 5 GHz the AP is assumed to use an 80 MHz block, as 802.11ac does.
"""

from __future__ import annotations

import re
from typing import Any

MAX_NETWORKS = 300
# 5 GHz 80 MHz blocks (first channel .. last channel).
_BLOCKS_80 = [(36, 48), (52, 64), (100, 112), (116, 128), (132, 144), (149, 161)]
_NON_OVERLAP_24 = (1, 6, 11)


def chan_freq(channel: int) -> int:
    if channel == 14:
        return 2484
    if channel < 14:
        return 2407 + 5 * channel
    return 5000 + 5 * channel


def _security(block: str) -> str:
    rsn = re.search(r"\n\tRSN:(.*?)(?=\n\t\S|\Z)", block, re.S)
    if rsn:
        suites = re.search(r"Authentication suites: (.*)", rsn.group(1))
        names = suites.group(1).split() if suites else []
        out = []
        if "PSK" in names or "PSK/SHA-256" in names:
            out.append("WPA2")
        if "SAE" in names:
            out.append("WPA3")
        if "IEEE" in names or "802.1X" in " ".join(names):
            out.append("802.1X")
        return " ".join(out) or "WPA2"
    if "\n\tWPA:" in block:
        return "WPA1"
    if re.search(r"\n\tcapability:.*Privacy", block):
        return "WEP"
    return ""


def parse_iw_scan(text: str) -> list[dict[str, Any]]:
    """Networks (one per BSSID) from `iw dev <if> scan`."""
    nets = []
    blocks = re.split(r"(?m)^(?=BSS [0-9a-fA-F:]{17})", text)
    for block in blocks:
        m = re.match(r"BSS ([0-9a-fA-F:]{17})", block)
        if not m:
            continue

        def field(pattern: str, b: str = block) -> str | None:
            f = re.search(pattern, b, re.M)
            return f.group(1) if f else None

        freq_s = field(r"^\tfreq: ([\d.]+)")
        if not freq_s:
            continue
        freq = round(float(freq_s))
        signal = field(r"^\tsignal: (-?[\d.]+) dBm")
        ds = field(r"DS Parameter set: channel (\d+)")
        primary = field(r"\* primary channel: (\d+)")
        channel = int(primary or ds or 0) or _freq_chan(freq)
        width, center = 20, freq
        offset = field(r"\* secondary channel offset: (\w+)")
        if offset == "above":
            width, center = 40, freq + 10
        elif offset == "below":
            width, center = 40, freq - 10
        vht_w = field(r"\* channel width: (\d) \(")
        seg1 = field(r"\* center freq segment 1: (\d+)")
        seg2 = field(r"\* center freq segment 2: (\d+)")
        if vht_w in ("1", "2", "3") and seg1 and int(seg1):
            if vht_w == "2" or (seg2 and int(seg2) and abs(int(seg2) - int(seg1)) == 8):
                width, center = 160, chan_freq(int(seg2) if vht_w != "2" else int(seg1))
            else:
                width, center = 80, chan_freq(int(seg1))
        util = field(r"\* channel utili[sz]ation: (\d+)/255")
        stations = field(r"\* station count: (\d+)")
        dbm = float(signal) if signal else None
        nets.append(
            {
                "bssid": m.group(1).lower(),
                "ssid": field(r"^\tSSID: (.*)$") or "",
                "freq": freq,
                "channel": channel,
                "band": "2.4" if freq < 3000 else "5" if freq < 5925 else "6",
                "signal_dbm": dbm,
                # NetworkManager's percentage, so the scan table reads the same.
                "signal": max(0, min(100, round(2 * (dbm + 100)))) if dbm else None,
                "width_mhz": width,
                "center_freq": center,
                "utilisation_pct": round(int(util) * 100 / 255) if util else None,
                "stations": int(stations) if stations else None,
                "security": _security(block),
                "in_use": "-- associated" in block.splitlines()[0],
            }
        )
    return nets


def _freq_chan(freq: int) -> int:
    if freq == 2484:
        return 14
    if freq < 3000:
        return (freq - 2407) // 5
    return (freq - 5000) // 5


def parse_survey_dump(text: str) -> dict[int, dict[str, Any]]:
    """Per-frequency noise and busy time from `iw dev <if> survey dump`."""
    out: dict[int, dict[str, Any]] = {}
    cur: dict[str, Any] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if m := re.match(r"frequency:\s+(\d+)", line):
            cur = {"in_use": "[in use]" in line}
            out[int(m.group(1))] = cur
        elif cur is None:
            continue
        elif m := re.match(r"noise:\s+(-?\d+) dBm", line):
            cur["noise_dbm"] = int(m.group(1))
        elif m := re.match(r"channel active time:\s+(\d+) ms", line):
            cur["active_ms"] = int(m.group(1))
        elif m := re.match(r"channel busy time:\s+(\d+) ms", line):
            cur["busy_ms"] = int(m.group(1))
    for v in out.values():
        if v.get("active_ms"):
            v["busy_pct"] = round(100 * v.get("busy_ms", 0) / v["active_ms"])
    return out


def merge_passes(passes: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """One entry per BSSID across scans: strongest reading, times seen."""
    merged: dict[str, dict[str, Any]] = {}
    for nets in passes:
        for n in nets:
            prev = merged.get(n["bssid"])
            if prev is None:
                merged[n["bssid"]] = {**n, "seen": 1}
                continue
            prev["seen"] += 1
            if (n["signal_dbm"] or -200) > (prev["signal_dbm"] or -200):
                prev.update({k: v for k, v in n.items() if k != "seen"})
            prev["in_use"] = prev["in_use"] or n["in_use"]
    nets = sorted(merged.values(), key=lambda n: -(n["signal_dbm"] or -200))
    return nets[:MAX_NETWORKS]


def _span(center: float, width: float) -> tuple[float, float]:
    return center - width / 2, center + width / 2


def _overlaps(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _weight(dbm: float | None) -> float:
    """How much a neighbour interferes: a -40 dBm one 55, a -90 dBm one 5."""
    return max(1.0, min(60.0, (dbm if dbm is not None else -90.0) + 95.0))


def _net_span(n: dict[str, Any]) -> tuple[float, float]:
    # A 20 MHz 2.4 GHz signal spreads over ~22 MHz: channels 4 apart clash.
    width = 22 if n["band"] == "2.4" and n["width_mhz"] == 20 else n["width_mhz"]
    return _span(n["center_freq"], width)


def _ap_span(ch: dict[str, Any]) -> tuple[float, float]:
    if ch["band"] == "2.4":
        return _span(ch["freq"], 22)
    for lo, hi in _BLOCKS_80:
        if lo <= ch["channel"] <= hi:
            return chan_freq(lo) - 10, chan_freq(hi) + 10
    return _span(ch["freq"], 20)


def analyse(
    channels: list[dict[str, Any]],
    nets: list[dict[str, Any]],
    survey: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """Per-channel picture and the recommended channels."""
    rows = []
    for ch in channels:
        if ch["disabled"]:
            continue
        on = [
            n for n in nets if n["channel"] == ch["channel"] and n["band"] == ch["band"]
        ]
        ap_ok = not ch["no_ir"] and not ch["radar"]
        span = _ap_span(ch)
        near = [
            n for n in nets if n["band"] == ch["band"] and _overlaps(span, _net_span(n))
        ]
        sv = survey.get(ch["freq"], {})
        busy = sv.get("busy_pct")
        score = sum(_weight(n["signal_dbm"]) for n in near)
        # Same primary channel: they share every beacon slot, not just edges.
        score += sum(_weight(n["signal_dbm"]) for n in on)
        if busy is not None:
            score += busy
        rows.append(
            {
                "channel": ch["channel"],
                "freq": ch["freq"],
                "band": ch["band"],
                "networks": len(on),
                "overlapping": len(near),
                "strongest_dbm": max(
                    (n["signal_dbm"] for n in on if n["signal_dbm"] is not None),
                    default=None,
                ),
                "busy_pct": busy,
                "noise_dbm": sv.get("noise_dbm"),
                "ap_ok": ap_ok,
                "radar": ch["radar"],
                "ap_score": round(score, 1) if ap_ok else None,
            }
        )
    return {"channels": rows, "recommend": recommend(rows)}


def recommend(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    heard = [r for r in rows if r["networks"]]
    if heard:
        best = max(
            heard, key=lambda r: (r["networks"], r["strongest_dbm"] or -200, -r["freq"])
        )
        out["monitor"] = {
            "channel": best["channel"],
            "band": best["band"],
            "width": "20",
            "why": f"most networks: {best['networks']} on channel {best['channel']} "
            f"({best['band']} GHz)",
        }
    per_band: dict[str, dict[str, Any]] = {}
    for band in ("5", "2.4"):
        cands = [r for r in rows if r["band"] == band and r["ap_ok"]]
        if band == "2.4":
            cands = [r for r in cands if r["channel"] in _NON_OVERLAP_24] or cands
        if not cands:
            continue
        best = min(cands, key=lambda r: (r["ap_score"], r["busy_pct"] or 0, r["freq"]))
        per_band[band] = {
            "band": band,
            "channel": best["channel"],
            "score": best["ap_score"],
            "why": (
                f"quietest {band} GHz channel: {best['overlapping']} network"
                f"{'' if best['overlapping'] == 1 else 's'} overlap it"
                + (
                    f", airtime {best['busy_pct']}% busy"
                    if best["busy_pct"] is not None
                    else ""
                )
            ),
        }
    if per_band:
        # 5 GHz unless it is no quieter: more room, and 2.4 GHz is shared
        # with Bluetooth and microwaves. 2.4 GHz reaches further, though.
        first = per_band.get("5") or per_band["2.4"]
        if (
            "5" in per_band
            and "2.4" in per_band
            and per_band["2.4"]["score"] < first["score"] / 2
        ):
            first = per_band["2.4"]
        out["ap"] = {
            **first,
            "alternatives": [v for k, v in per_band.items() if k != first["band"]],
        }
    return out
