"""Agent-side internet speed test, run from the Pi (which reaches the internet
through the router), using Cloudflare's public speed endpoints. Dependency-free
(stdlib urllib) so the agent gains no runtime dependency; the blocking work is
run in a thread by the endpoint.

This consumes bandwidth each run (down_bytes + up_bytes) and sends traffic to an
external service, so it is on-demand only — never run automatically by the
poller. No user or host details are sent beyond a generic User-Agent.
"""

from __future__ import annotations

import statistics
import time
import urllib.error
import urllib.request
from typing import Any

_DOWN = "https://speed.cloudflare.com/__down?bytes={n}"
_UP = "https://speed.cloudflare.com/__up"
_UA = {"User-Agent": "pimon speedtest"}

DEFAULT_DOWN_BYTES = 20_000_000
DEFAULT_UP_BYTES = 8_000_000
MAX_BYTES = 100_000_000
_LATENCY_PROBES = 5


def _mbps(nbytes: int, seconds: float) -> float:
    return round(nbytes * 8 / seconds / 1e6, 1) if seconds > 0 else 0.0


def _latency(timeout: float) -> tuple[float | None, float | None, str]:
    """Round-trip to the nearest Cloudflare PoP a few times; return
    (avg_ms, jitter_ms, colo). Jitter is the population stdev of the probes."""
    samples: list[float] = []
    server = ""
    for _ in range(_LATENCY_PROBES):
        try:
            req = urllib.request.Request(_DOWN.format(n=0), headers=_UA)
            t0 = time.perf_counter()
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                resp.read()
                server = server or resp.headers.get("cf-meta-colo", "")
            samples.append((time.perf_counter() - t0) * 1000)
        except OSError:
            continue
    if not samples:
        return None, None, server
    avg = round(statistics.fmean(samples), 1)
    jitter = round(statistics.pstdev(samples), 1) if len(samples) > 1 else 0.0
    return avg, jitter, server


def run_speedtest(
    down_bytes: int = DEFAULT_DOWN_BYTES,
    up_bytes: int = DEFAULT_UP_BYTES,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Measure latency, download and upload. Never raises: a failed leg leaves
    its figure at 0 and sets ok=False with an error string."""
    down_bytes = max(0, min(int(down_bytes), MAX_BYTES))
    up_bytes = max(0, min(int(up_bytes), MAX_BYTES))
    result: dict[str, Any] = {
        "ok": True,
        "down_mbps": 0.0,
        "up_mbps": 0.0,
        "latency_ms": None,
        "jitter_ms": None,
        "server": "",
        "down_bytes": down_bytes,
        "up_bytes": up_bytes,
        "ts": int(time.time()),
    }
    errors: list[str] = []

    result["latency_ms"], result["jitter_ms"], result["server"] = _latency(timeout)

    try:
        req = urllib.request.Request(_DOWN.format(n=down_bytes), headers=_UA)
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            t0 = time.perf_counter()  # time the transfer, not the handshake
            received = 0
            while chunk := resp.read(65536):
                received += len(chunk)
            result["down_mbps"] = _mbps(received, time.perf_counter() - t0)
            if not result["server"]:
                result["server"] = resp.headers.get("cf-meta-colo", "")
    except (OSError, urllib.error.URLError) as exc:
        errors.append(f"download failed: {exc}")

    try:
        payload = b"\0" * up_bytes
        req = urllib.request.Request(_UP, data=payload, headers=_UA, method="POST")
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            resp.read()
        result["up_mbps"] = _mbps(up_bytes, time.perf_counter() - t0)
    except (OSError, urllib.error.URLError) as exc:
        errors.append(f"upload failed: {exc}")

    if errors:
        result["ok"] = False
        result["error"] = "; ".join(errors)
    return result
