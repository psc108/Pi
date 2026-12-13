"""Agent-side speed test, with Cloudflare's endpoints mocked (no real network)."""

from __future__ import annotations

import io
import urllib.error

import pytest

from pimon.agent import speedtest


class _FakeResp(io.BytesIO):
    def __init__(self, data: bytes, colo: str = "LHR") -> None:
        super().__init__(data)
        self.headers = {"cf-meta-colo": colo}

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *a: object) -> None:
        self.close()


def test_run_speedtest_measures_and_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: dict[str, int] = {}

    def fake_urlopen(req, timeout):  # noqa: ANN001, ARG001
        url = req.full_url
        if "__down" in url:
            n = int(url.split("bytes=")[1])
            return _FakeResp(b"\0" * n)
        sent["up"] = len(req.data or b"")  # upload payload size
        return _FakeResp(b"ok")

    monkeypatch.setattr(speedtest.urllib.request, "urlopen", fake_urlopen)
    r = speedtest.run_speedtest(down_bytes=1_000_000, up_bytes=500_000)
    assert r["ok"] is True
    assert r["down_mbps"] > 0 and r["up_mbps"] > 0
    assert r["server"] == "LHR"
    assert r["latency_ms"] is not None
    assert r["down_bytes"] == 1_000_000 and sent["up"] == 500_000
    # sizes are capped
    r2 = speedtest.run_speedtest(down_bytes=10**12, up_bytes=0)
    assert r2["down_bytes"] == speedtest.MAX_BYTES


def test_run_speedtest_reports_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(req, timeout):  # noqa: ANN001, ARG001
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(speedtest.urllib.request, "urlopen", boom)
    r = speedtest.run_speedtest(down_bytes=1000, up_bytes=1000)
    assert r["ok"] is False
    assert "download failed" in r["error"] and "upload failed" in r["error"]
    assert r["down_mbps"] == 0.0 and r["up_mbps"] == 0.0
