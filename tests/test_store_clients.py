"""Per-client router traffic store: cumulative counters -> usage and rates."""

from __future__ import annotations

import time
from pathlib import Path

from pimon.hub.store import Store


def _poll(store: Store, node: str, ts: float, samples: dict[str, tuple]) -> None:
    """samples: {mac: (name, rx_cumulative, tx_cumulative)}."""
    rows = [
        {"mac": mac, "name": name, "rx": rx, "tx": tx}
        for mac, (name, rx, tx) in samples.items()
    ]
    store.client_write(node, ts, rows)


def test_client_usage_sums_counter_deltas(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.db")
    t = int(time.time()) - 1000
    # Two devices, cumulative WAN counters climbing over three polls.
    _poll(store, "pi", t, {"AA": ("phone", 1000, 500), "BB": ("tv", 10, 10)})
    _poll(store, "pi", t + 300, {"AA": ("phone", 3000, 1500), "BB": ("tv", 10, 10)})
    _poll(store, "pi", t + 600, {"AA": ("phone", 4000, 2000), "BB": ("tv", 60, 10)})
    usage = store.client_usage("pi", since=t - 10)
    by = {c["mac"]: c for c in usage["clients"]}
    # AA used (3000-1000)+(4000-3000)=3000 rx, (1500-500)+(2000-1500)=1500 tx
    assert by["AA"]["rx"] == 3000 and by["AA"]["tx"] == 1500
    assert by["AA"]["total"] == 4500
    assert by["BB"]["rx"] == 50 and by["BB"]["tx"] == 0
    # ranked by total, so the phone is first
    assert usage["clients"][0]["mac"] == "AA"
    assert usage["clients"][0]["name"] == "phone"
    assert usage["network"] == {"rx": 3050, "tx": 1500}
    store.close()


def test_client_usage_ignores_counter_reset(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.db")
    t = int(time.time()) - 1000
    # Counter resets (device reconnect/router reboot) must not count as usage.
    _poll(store, "pi", t, {"AA": ("phone", 5000, 0)})
    _poll(store, "pi", t + 300, {"AA": ("phone", 100, 0)})  # reset downward
    _poll(store, "pi", t + 600, {"AA": ("phone", 900, 0)})  # +800 after reset
    usage = store.client_usage("pi", since=t - 10)
    assert usage["clients"][0]["rx"] == 800  # the pre-reset drop is skipped
    store.close()


def test_client_usage_window_excludes_old(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.db")
    t = int(time.time())
    _poll(store, "pi", t - 10000, {"AA": ("phone", 0, 0)})
    _poll(store, "pi", t - 9700, {"AA": ("phone", 9999, 0)})  # old traffic
    _poll(store, "pi", t - 300, {"AA": ("phone", 10000, 0)})
    _poll(store, "pi", t, {"AA": ("phone", 10500, 0)})
    usage = store.client_usage("pi", since=t - 600)  # last 10 min only
    assert usage["clients"][0]["rx"] == 500  # only the in-window delta
    store.close()


def test_client_series_rate(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.db")
    t = int(time.time()) - 1000
    _poll(store, "pi", t, {"AA": ("phone", 0, 0)})
    _poll(store, "pi", t + 100, {"AA": ("phone", 100_000, 0)})  # 1000 B/s over 100 s
    series = store.client_series("pi", "AA", since=t - 10)
    assert series["rx"], "expected an rx rate point"
    assert any(abs(v - 1000.0) < 1.0 for _, v in series["rx"])
    store.close()


def test_client_prune_removes_old_samples(tmp_path: Path) -> None:
    store = Store(tmp_path / "h.db")
    t = int(time.time())
    _poll(store, "pi", t - 1000, {"AA": ("phone", 1, 1)})
    _poll(store, "pi", t, {"AA": ("phone", 2, 2)})
    store.prune(t - 500)
    usage = store.client_usage("pi", since=t - 2000)
    # only one sample left, so no delta -> no usage
    assert usage["clients"] == [] or usage["clients"][0]["total"] == 0
    store.close()


def test_client_activity_hourly_and_daynight(tmp_path: Path) -> None:
    import datetime

    store = Store(tmp_path / "h.db")

    # Build samples at two known local hours: 03:00 (overnight) and 14:00 (day).
    def at(hour: int, day_offset: int = 0) -> int:
        now = datetime.datetime.now()
        d = (now - datetime.timedelta(days=day_offset)).replace(
            hour=hour, minute=0, second=0, microsecond=0
        )
        return int(d.timestamp())

    # overnight: 03:00 two samples, +2000 delta
    _poll(store, "pi", at(3), {"AA": ("phone", 0, 0)})
    _poll(store, "pi", at(3) + 60, {"AA": ("phone", 2000, 0)})
    # daytime: 14:00 two samples, +500 delta
    _poll(store, "pi", at(14), {"AA": ("phone", 2000, 0)})
    _poll(store, "pi", at(14) + 60, {"AA": ("phone", 2500, 0)})
    act = store.client_activity("pi", since=at(3) - 3600, until=at(14) + 3600)
    assert act["hourly"][3] == 2000.0
    assert act["hourly"][14] == 500.0
    dn = {c["mac"]: c for c in act["daynight"]}
    assert dn["AA"]["night"] == 2000.0
    assert dn["AA"]["day"] == 500.0
    store.close()


def test_speedtest_write_history_and_stats(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    now = int(time.time())
    store.speedtest_write(
        "pi",
        now - 100,
        {
            "ok": True,
            "down_mbps": 100.0,
            "up_mbps": 20.0,
            "latency_ms": 12.0,
            "jitter_ms": 1.0,
            "server": "LHR",
        },
    )
    store.speedtest_write(
        "pi",
        now,
        {
            "ok": True,
            "down_mbps": 200.0,
            "up_mbps": 40.0,
            "latency_ms": 10.0,
            "jitter_ms": 2.0,
            "server": "LHR",
        },
    )
    store.speedtest_write(
        "pi",
        now - 50,
        {
            "ok": False,
            "down_mbps": 0.0,
            "up_mbps": 0.0,
            "latency_ms": None,
            "jitter_ms": None,
            "server": "",
        },
    )
    h = store.speedtest_history("pi", limit=10)
    assert h["latest"]["ts"] == now and h["latest"]["down_mbps"] == 200.0
    assert [r["ts"] for r in h["runs"]] == [now, now - 50, now - 100]  # newest first
    # stats only over ok runs
    assert h["stats"]["down_mbps"] == {"avg": 150.0, "max": 200.0, "min": 100.0}
    assert h["stats"]["up_mbps"]["avg"] == 30.0
    # pruning drops old rows
    store.prune(now - 10)
    assert store.speedtest_history("pi")["latest"]["ts"] == now
    assert len(store.speedtest_history("pi")["runs"]) == 1
    store.close()
