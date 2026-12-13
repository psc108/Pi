"""SQLite time-series store for the hub.

A narrow (node, metric, ts, value) table keeps the schema stable as new metrics
are added. At 5 s polling, ~15 metrics and 7 days' retention, each Pi adds roughly
1.8M rows (~60 MB); fine for SQLite on an SSD, and on an SD card raise the poll
interval or cut retention.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    node   TEXT    NOT NULL,
    metric TEXT    NOT NULL,
    ts     INTEGER NOT NULL,
    value  REAL,
    PRIMARY KEY (node, metric, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS samples_ts ON samples (ts);
CREATE TABLE IF NOT EXISTS client_samples (
    node   TEXT    NOT NULL,
    mac    TEXT    NOT NULL,
    metric TEXT    NOT NULL,   -- 'rx' | 'tx', cumulative WAN bytes
    ts     INTEGER NOT NULL,
    value  REAL,
    PRIMARY KEY (node, mac, metric, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS client_samples_ts ON client_samples (ts);
CREATE TABLE IF NOT EXISTS clients (
    node      TEXT NOT NULL,
    mac       TEXT NOT NULL,
    name      TEXT,
    ip        TEXT,
    last_seen REAL,
    PRIMARY KEY (node, mac)
);
CREATE TABLE IF NOT EXISTS audit (
    id      INTEGER PRIMARY KEY,
    ts      REAL    NOT NULL,
    user    TEXT,
    node    TEXT    NOT NULL,
    service TEXT    NOT NULL,
    action  TEXT    NOT NULL,
    ok      INTEGER NOT NULL,
    message TEXT
);
CREATE INDEX IF NOT EXISTS audit_node ON audit (node, ts);
CREATE TABLE IF NOT EXISTS speedtests (
    node       TEXT    NOT NULL,
    ts         INTEGER NOT NULL,
    ok         INTEGER NOT NULL,
    down_mbps  REAL,
    up_mbps    REAL,
    latency_ms REAL,
    jitter_ms  REAL,
    server     TEXT,
    PRIMARY KEY (node, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS speedtests_ts ON speedtests (ts);
"""
AUDIT_LIMIT = 200

MAX_POINTS = 600


def flatten_metrics(m: dict[str, Any]) -> dict[str, float]:
    """Pick the headline series worth keeping history for from a snapshot."""
    out: dict[str, float | None] = {}
    cpu = m.get("cpu") or {}
    out["cpu.percent"] = cpu.get("percent")
    out["cpu.load1"] = (cpu.get("load") or {}).get("1m")
    out["cpu.freq_mhz"] = (cpu.get("freq_mhz") or {}).get("current")
    out["thermal.soc_c"] = (m.get("thermal") or {}).get("soc_c")
    mem = m.get("memory") or {}
    out["memory.percent"] = mem.get("percent")
    out["swap.percent"] = (mem.get("swap") or {}).get("percent")

    root = next((d for d in m.get("disks") or [] if d.get("mountpoint") == "/"), None)
    out["disk.root_percent"] = root.get("percent") if root else None

    def total(rows: Iterable[dict[str, Any]], key: str) -> float | None:
        vals = [r[key] for r in rows if r.get(key) is not None]
        return sum(vals) if vals else None

    nics = [n for n in m.get("network") or [] if n.get("name") != "lo"]
    out["net.rx_bps"] = total(nics, "rx_bps")
    out["net.tx_bps"] = total(nics, "tx_bps")
    disk_io = m.get("disk_io") or []
    out["disk.read_bps"] = total(disk_io, "read_bps")
    out["disk.write_bps"] = total(disk_io, "write_bps")

    power = m.get("power") or {}
    out["power.core_v"] = (power.get("volts") or {}).get("core")
    throttled = power.get("throttled")
    out["power.throttled"] = (
        (1.0 if throttled["active"] else 0.0) if throttled else None
    )
    clocks = m.get("clocks_mhz") or {}
    out["clock.arm_mhz"] = clocks.get("arm")
    out["clock.core_mhz"] = clocks.get("core")
    wireless = m.get("wireless") or []
    out["wifi.signal_dbm"] = wireless[0].get("signal_dbm") if wireless else None
    return {k: float(v) for k, v in out.items() if v is not None}


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # One connection guarded by a lock: writes are tiny and infrequent, and
        # check_same_thread=False lets asyncio.to_thread workers share it.
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)

    def execute(self, sql: str, args: tuple[Any, ...] = ()) -> int | None:
        """Run one statement in its own transaction; returns lastrowid."""
        with self._lock, self._conn:
            return self._conn.execute(sql, args).lastrowid

    def query(self, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def executescript(self, script: str) -> None:
        with self._lock:
            self._conn.executescript(script)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def write(self, node: str, ts: float, values: dict[str, float]) -> None:
        rows = [(node, metric, int(ts), value) for metric, value in values.items()]
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO samples (node, metric, ts, value) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )

    def history(
        self, node: str, metrics: list[str], since: float, until: float | None = None
    ) -> dict[str, list[tuple[int, float]]]:
        until = until or time.time()
        # Average into buckets so a 7-day view still returns <= MAX_POINTS points.
        bucket = max(1, int((until - since) / MAX_POINTS))
        out: dict[str, list[tuple[int, float]]] = {}
        with self._lock:
            for metric in metrics:
                rows = self._conn.execute(
                    "SELECT (ts / ?) * ? AS t, AVG(value) FROM samples "
                    "WHERE node = ? AND metric = ? AND ts BETWEEN ? AND ? "
                    "GROUP BY t ORDER BY t",
                    (bucket, bucket, node, metric, int(since), int(until)),
                ).fetchall()
                out[metric] = [(int(t), round(v, 3)) for t, v in rows]
        return out

    # -------------------------------------------------- per-client traffic
    def client_write(self, node: str, ts: float, rows: list[dict[str, Any]]) -> None:
        """Record a router poll: each row is {mac, name?, ip?, rx?, tx?} where
        rx/tx are cumulative WAN byte counters."""
        ts = int(ts)
        with self._lock, self._conn:
            for r in rows:
                mac = r.get("mac")
                if not mac:
                    continue
                self._conn.execute(
                    "INSERT OR REPLACE INTO clients (node, mac, name, ip, last_seen) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (node, mac, r.get("name"), r.get("ip"), ts),
                )
                for metric in ("rx", "tx"):
                    v = r.get(metric)
                    if v is not None:
                        self._conn.execute(
                            "INSERT OR REPLACE INTO client_samples "
                            "(node, mac, metric, ts, value) VALUES (?, ?, ?, ?, ?)",
                            (node, mac, metric, ts, float(v)),
                        )

    def client_usage(
        self, node: str, since: float, until: float | None = None
    ) -> dict[str, Any]:
        """Bytes used per device in the window, from the cumulative counters.
        Sums positive consecutive deltas (a negative delta is a counter reset
        on reconnect/reboot and is skipped). Returns a per-device ranking and
        the network totals."""
        until = until or time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT mac, metric, SUM(d) FROM ("
                "  SELECT mac, metric, value - LAG(value) OVER "
                "    (PARTITION BY mac, metric ORDER BY ts) AS d"
                "  FROM client_samples"
                "  WHERE node = ? AND ts BETWEEN ? AND ?"
                ") WHERE d >= 0 GROUP BY mac, metric",
                (node, int(since), int(until)),
            ).fetchall()
            names = dict(
                self._conn.execute(
                    "SELECT mac, name FROM clients WHERE node = ?", (node,)
                ).fetchall()
            )
            seen = dict(
                self._conn.execute(
                    "SELECT mac, last_seen FROM clients WHERE node = ?", (node,)
                ).fetchall()
            )
        by_mac: dict[str, dict[str, float]] = {}
        for mac, metric, total in rows:
            by_mac.setdefault(mac, {})[metric] = float(total or 0.0)
        clients = [
            {
                "mac": mac,
                "name": names.get(mac) or "",
                "last_seen": seen.get(mac),
                "rx": v.get("rx", 0.0),
                "tx": v.get("tx", 0.0),
                "total": v.get("rx", 0.0) + v.get("tx", 0.0),
            }
            for mac, v in by_mac.items()
        ]
        clients.sort(key=lambda c: c["total"], reverse=True)
        return {
            "clients": clients,
            "network": {
                "rx": sum(c["rx"] for c in clients),
                "tx": sum(c["tx"] for c in clients),
            },
            "since": int(since),
            "until": int(until),
        }

    def client_activity(
        self, node: str, since: float, until: float | None = None
    ) -> dict[str, Any]:
        """When the network is used: a 24-slot bytes-per-local-hour profile, and
        a per-device day (07:00-22:59) vs overnight (23:00-06:59) split. Each
        counter delta is attributed to the local hour of its sample."""
        until = until or time.time()
        with self._lock:
            daynight = self._conn.execute(
                "SELECT mac,"
                "  SUM(CASE WHEN h BETWEEN 7 AND 22 THEN d ELSE 0 END),"
                "  SUM(CASE WHEN h < 7 OR h > 22 THEN d ELSE 0 END)"
                " FROM (SELECT mac,"
                "    CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) AS h,"
                "    value - LAG(value) OVER (PARTITION BY mac, metric ORDER BY ts) d"
                "  FROM client_samples WHERE node = ? AND ts BETWEEN ? AND ?)"
                " WHERE d >= 0 GROUP BY mac",
                (node, int(since), int(until)),
            ).fetchall()
            hourly = self._conn.execute(
                "SELECT h, SUM(d) FROM (SELECT"
                "    CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) AS h,"
                "    value - LAG(value) OVER (PARTITION BY mac, metric ORDER BY ts) d"
                "  FROM client_samples WHERE node = ? AND ts BETWEEN ? AND ?)"
                " WHERE d >= 0 GROUP BY h",
                (node, int(since), int(until)),
            ).fetchall()
            names = dict(
                self._conn.execute(
                    "SELECT mac, name FROM clients WHERE node = ?", (node,)
                ).fetchall()
            )
        clients = [
            {
                "mac": mac,
                "name": names.get(mac) or "",
                "day": float(day or 0.0),
                "night": float(night or 0.0),
                "total": float((day or 0.0) + (night or 0.0)),
            }
            for mac, day, night in daynight
        ]
        clients.sort(key=lambda c: c["total"], reverse=True)
        buckets = [0.0] * 24
        for h, b in hourly:
            if h is not None:
                buckets[int(h)] = float(b or 0.0)
        return {
            "daynight": clients,
            "hourly": buckets,
            "since": int(since),
            "until": int(until),
        }

    def client_series(
        self, node: str, mac: str, since: float, until: float | None = None
    ) -> dict[str, list[tuple[int, float]]]:
        """Per-device throughput (bytes/s) over time, bucketed to <=MAX_POINTS
        points, from the cumulative counters."""
        until = until or time.time()
        bucket = max(1, int((until - since) / MAX_POINTS))
        out: dict[str, list[tuple[int, float]]] = {}
        with self._lock:
            for metric in ("rx", "tx"):
                rows = self._conn.execute(
                    "SELECT (ts / ?) * ? AS t, MAX(d) FROM ("
                    "  SELECT ts,"
                    "    (value - LAG(value) OVER (ORDER BY ts)) /"
                    "    NULLIF(ts - LAG(ts) OVER (ORDER BY ts), 0) AS d"
                    "  FROM client_samples"
                    "  WHERE node = ? AND mac = ? AND metric = ? AND ts BETWEEN ? AND ?"
                    ") WHERE d >= 0 GROUP BY t ORDER BY t",
                    (bucket, bucket, node, mac, metric, int(since), int(until)),
                ).fetchall()
                out[metric] = [(int(t), round(v, 2)) for t, v in rows if v is not None]
        return out

    def speedtest_write(self, node: str, ts: float, r: dict[str, Any]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO speedtests "
                "(node, ts, ok, down_mbps, up_mbps, latency_ms, jitter_ms, server) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    node,
                    int(ts),
                    int(bool(r.get("ok"))),
                    r.get("down_mbps"),
                    r.get("up_mbps"),
                    r.get("latency_ms"),
                    r.get("jitter_ms"),
                    r.get("server"),
                ),
            )

    def speedtest_history(self, node: str, limit: int = 50) -> dict[str, Any]:
        """Recent runs (newest first) plus the latest result and simple stats
        over the successful runs returned."""
        keys = ("ts", "ok", "down_mbps", "up_mbps", "latency_ms", "jitter_ms", "server")
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, ok, down_mbps, up_mbps, latency_ms, jitter_ms, server "
                "FROM speedtests WHERE node = ? ORDER BY ts DESC LIMIT ?",
                (node, min(max(int(limit), 1), 500)),
            ).fetchall()
        runs = [dict(zip(keys, r, strict=True)) | {"ok": bool(r[1])} for r in rows]
        ok_runs = [r for r in runs if r["ok"]]
        stats = {}
        for field in ("down_mbps", "up_mbps", "latency_ms"):
            vals = [r[field] for r in ok_runs if r[field] is not None]
            if vals:
                stats[field] = {
                    "avg": round(sum(vals) / len(vals), 1),
                    "max": round(max(vals), 1),
                    "min": round(min(vals), 1),
                }
        return {"latest": runs[0] if runs else None, "runs": runs, "stats": stats}

    def audit_write(
        self,
        user: str | None,
        node: str,
        service: str,
        action: str,
        ok: bool,
        message: str,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO audit (ts, user, node, service, action, ok, message) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (time.time(), user, node, service, action, int(ok), message[:2000]),
            )

    def audit_list(
        self, node: str | None = None, service: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        sql = "SELECT ts, user, node, service, action, ok, message FROM audit"
        where, args = [], []
        if node:
            where.append("node = ?")
            args.append(node)
        if service:
            where.append("service = ?")
            args.append(service)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(min(max(limit, 1), AUDIT_LIMIT))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        keys = ("ts", "user", "node", "service", "action", "ok", "message")
        return [dict(zip(keys, r, strict=True)) | {"ok": bool(r[5])} for r in rows]

    def prune(self, older_than: float) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM samples WHERE ts < ?", (int(older_than),)
            )
            self._conn.execute(
                "DELETE FROM client_samples WHERE ts < ?", (int(older_than),)
            )
            self._conn.execute(
                "DELETE FROM speedtests WHERE ts < ?", (int(older_than),)
            )
            return cur.rowcount
