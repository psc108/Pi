"""Dynamic metric collection.

The ``Sampler`` runs on background threads and caches the latest snapshot, so API
requests are cheap, rate counters (network, disk, CPU) are measured over a fixed
interval no matter how many clients poll, and slow probes (apt, systemd) never
block the fast path.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import psutil

from pimon.agent.hardware import collect_static_info, read_text
from pimon.agent.vcgencmd import VcGenCmd
from pimon.helper.units import SHOW_PROPS, parse_show, restart_refusal

log = logging.getLogger(__name__)

# Pseudo/virtual filesystems and block devices that are noise on a Pi.
_SKIP_FSTYPES = {"squashfs", "tmpfs", "devtmpfs", "overlay", "ramfs"}
# dm-* are device-mapper layers over a physical disk; counting them as well as the
# disk would double the I/O totals.
_SKIP_DISK_PREFIXES = ("loop", "ram", "zram", "dm-")
TOP_N_PROCESSES = 10


class RateTracker:
    """Turns monotonically increasing counters into per-second rates."""

    def __init__(self) -> None:
        self._prev: dict[str, tuple[float, float]] = {}

    def rate(self, key: str, value: float, now: float) -> float | None:
        prev = self._prev.get(key)
        self._prev[key] = (now, value)
        if prev is None:
            return None
        elapsed = now - prev[0]
        # A counter going backwards means a wrap or interface reset.
        if elapsed <= 0 or value < prev[1]:
            return None
        return (value - prev[1]) / elapsed


def _run(cmd: list[str], timeout: float = 20.0) -> str | None:
    if shutil.which(cmd[0]) is None:
        return None
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.warning("%s failed: %s", cmd[0], exc)
        return None
    if result.returncode != 0:
        log.debug("%s exited %d: %s", cmd[0], result.returncode, result.stderr.strip())
        return None
    return result.stdout


def parse_apt_upgradable(text: str) -> list[dict[str, str]]:
    """Parse ``apt list --upgradable`` output.

    Line shape: ``name/suite new_version arch [upgradable from: old_version]``
    """
    packages = []
    for line in text.splitlines():
        if "[upgradable from:" not in line:
            continue
        head, _, tail = line.partition(" [upgradable from: ")
        parts = head.split()
        if len(parts) < 3:
            continue
        name, _, suite = parts[0].partition("/")
        packages.append(
            {
                "name": name,
                "suite": suite,
                "new_version": parts[1],
                "arch": parts[2],
                "current_version": tail.rstrip("]").strip(),
            }
        )
    return packages


_APT_STATE_FILES = (Path("/var/lib/dpkg/status"), Path("/var/cache/apt/pkgcache.bin"))


def _apt_stamp() -> tuple[float, ...]:
    """Modification times of apt's cache and dpkg's database."""
    out = []
    for path in _APT_STATE_FILES:
        try:
            out.append(path.stat().st_mtime)
        except OSError:
            out.append(0.0)
    return tuple(out)


def parse_proc_wireless(text: str | None) -> list[dict[str, Any]]:
    """Parse /proc/net/wireless (link quality, signal dBm, noise dBm)."""
    out = []
    for line in (text or "").splitlines()[2:]:
        iface, sep, rest = line.partition(":")
        fields = rest.split()
        if not sep or len(fields) < 4:
            continue

        def num(raw: str) -> float | None:
            try:
                return float(raw.rstrip("."))
            except ValueError:
                return None

        out.append(
            {
                "interface": iface.strip(),
                "link_quality": num(fields[1]),
                "signal_dbm": num(fields[2]),
                "noise_dbm": num(fields[3]),
            }
        )
    return out


# Enough for the dashboard; a node with more has bigger problems than the list.
MAX_FAILED_DETAILS = 50


def failed_unit_details(names: list[str] | None) -> list[dict[str, Any]] | None:
    """Why and when each failed unit failed: one `systemctl show` for them all.
    Reading unit state needs no privilege; acting on it goes via the helper."""
    if not names:
        return [] if names is not None else None
    out = _run(
        [
            "systemctl",
            "show",
            "--timestamp=unix",
            "--property=" + ",".join(SHOW_PROPS),
            "--",
            *names[:MAX_FAILED_DETAILS],
        ]
    )
    if out is None:
        return None
    keep = ("unit", "description", "active_state", "sub_state", "result", "type",
            "n_restarts", "failed_at")  # fmt: skip
    # The helper refuses these anyway; saying so up front lets the dashboard
    # offer only "Clear" for them.
    return [
        {**{k: u[k] for k in keep}, "restart_refusal": restart_refusal(u["unit"], u)}
        for u in parse_show(out)
    ]


class Sampler:
    def __init__(
        self,
        vc: VcGenCmd | None = None,
        sample_interval: float = 5.0,
        slow_interval: float = 60.0,
        updates_interval: float = 3600.0,
    ) -> None:
        self.vc = vc or VcGenCmd()
        self.sample_interval = sample_interval
        self.slow_interval = slow_interval
        self.updates_interval = updates_interval
        self._rates = RateTracker()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._info: dict[str, Any] = {}
        self._metrics: dict[str, Any] = {}
        self._slow: dict[str, Any] = {}
        self._updates: dict[str, Any] = {"checked_at": None, "count": None}
        self._apt_stamp = _apt_stamp()

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> None:
        self._info = collect_static_info(self.vc)
        # Prime counters so the first published sample already carries rates.
        psutil.cpu_percent(percpu=True)
        self.sample_once()
        self.slow_once()
        for target, name in (
            (self._loop_fast, "pimon-fast"),
            (self._loop_slow, "pimon-slow"),
            (self._loop_updates, "pimon-updates"),
        ):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=5)

    def _loop(self, interval: float, fn: Any) -> None:
        while not self._stop.wait(interval):
            try:
                fn()
            except Exception:  # noqa: BLE001 - a bad probe must not kill the loop
                log.exception("collector %s failed", fn.__name__)

    def _loop_fast(self) -> None:
        self._loop(self.sample_interval, self.sample_once)

    def _loop_slow(self) -> None:
        self._loop(self.slow_interval, self._slow_and_apt)

    def _slow_and_apt(self) -> None:
        self.slow_once()
        # After `apt update` or an upgrade, refresh the pending list now rather
        # than at the next hourly check.
        stamp = _apt_stamp()
        if stamp != self._apt_stamp and self._updates.get("checked_at") is not None:
            self.updates_once()
        self._apt_stamp = stamp

    def _loop_updates(self) -> None:
        # Run once soon after start, then on the long interval.
        if self._stop.wait(10):
            return
        try:
            self.updates_once()
        except Exception:  # noqa: BLE001
            log.exception("update check failed")
        self._loop(self.updates_interval, self.updates_once)

    # ---- public accessors ------------------------------------------------

    @property
    def info(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._info)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {**self._metrics, "system": {**self._slow, "updates": self._updates}}

    # ---- collectors ------------------------------------------------------

    def sample_once(self) -> None:
        now = time.time()
        metrics = {
            "timestamp": now,
            "uptime_s": now - psutil.boot_time(),
            "cpu": self._cpu(now),
            "thermal": self._thermal(),
            "power": self._power(),
            "clocks_mhz": self.vc.clocks_mhz() if self.vc.available else None,
            "memory": self._memory(),
            "disks": self._disks(),
            "disk_io": self._disk_io(now),
            "network": self._network(now),
            "wireless": parse_proc_wireless(read_text("/proc/net/wireless")),
            "processes": self._processes(),
        }
        with self._lock:
            self._metrics = metrics

    def slow_once(self) -> None:
        failed = _run(
            ["systemctl", "list-units", "--state=failed", "--no-legend", "--plain"]
        )
        names = (
            [line.split()[0] for line in failed.splitlines() if line.strip()]
            if failed is not None
            else None
        )
        slow = {
            "failed_units": names,
            "failed_unit_details": failed_unit_details(names),
            "reboot_required": Path("/var/run/reboot-required").exists(),
            "users": [
                {
                    "name": u.name,
                    "terminal": u.terminal,
                    "host": u.host,
                    "started": u.started,
                }
                for u in psutil.users()
            ],
        }
        with self._lock:
            self._slow = slow

    def updates_once(self) -> None:
        # Reads the local package cache only; refreshing it (apt update) needs root
        # and is left to the OS's apt-daily timer.
        output = _run(["apt", "list", "--upgradable"], timeout=120)
        packages = parse_apt_upgradable(output) if output is not None else None
        updates = {
            "checked_at": time.time(),
            "count": len(packages) if packages is not None else None,
            "packages": packages,
        }
        with self._lock:
            self._updates = updates

    def _cpu(self, now: float) -> dict[str, Any]:
        per_core = psutil.cpu_percent(percpu=True)
        freq = psutil.cpu_freq()
        times = psutil.cpu_times_percent()
        stats = psutil.cpu_stats()
        load1, load5, load15 = os.getloadavg()
        return {
            "percent": round(sum(per_core) / len(per_core), 1) if per_core else None,
            "per_core": per_core,
            "load": {"1m": load1, "5m": load5, "15m": load15},
            "freq_mhz": (
                {"current": freq.current, "min": freq.min, "max": freq.max}
                if freq
                else None
            ),
            "times_percent": times._asdict(),
            "ctx_switches_ps": self._rates.rate("cpu.ctx", stats.ctx_switches, now),
            "interrupts_ps": self._rates.rate("cpu.irq", stats.interrupts, now),
        }

    def _thermal(self) -> dict[str, Any]:
        zones = []
        for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
            raw = read_text(zone / "temp")
            try:
                temp = int(raw) / 1000 if raw else None
            except ValueError:
                temp = None
            zones.append(
                {"name": zone.name, "type": read_text(zone / "type"), "temp_c": temp}
            )
        cooling = []
        for dev in sorted(Path("/sys/class/thermal").glob("cooling_device*")):
            cooling.append(
                {
                    "name": dev.name,
                    "type": read_text(dev / "type"),
                    "cur_state": read_text(dev / "cur_state"),
                    "max_state": read_text(dev / "max_state"),
                }
            )
        fans = []
        for fan in Path("/sys/class/hwmon").glob("hwmon*/fan*_input"):
            rpm = read_text(fan)
            fans.append(
                {
                    "sensor": f"{fan.parent.name}/{fan.name}",
                    "rpm": int(rpm) if rpm and rpm.isdigit() else None,
                }
            )
        soc = self.vc.soc_temp() if self.vc.available else None
        if soc is None:
            soc = next(
                (
                    z["temp_c"]
                    for z in zones
                    if z["type"] in {"cpu-thermal", "x86_pkg_temp"}
                ),
                zones[0]["temp_c"] if zones else None,
            )
        return {"soc_c": soc, "zones": zones, "cooling_devices": cooling, "fans": fans}

    def _power(self) -> dict[str, Any] | None:
        if not self.vc.available:
            return None
        return {"throttled": self.vc.throttled(), "volts": self.vc.voltages()}

    def _memory(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()
        return {
            "total": vm.total,
            "available": vm.available,
            "used": vm.used,
            "free": vm.free,
            "buffers": getattr(vm, "buffers", None),
            "cached": getattr(vm, "cached", None),
            "percent": vm.percent,
            "swap": {"total": sw.total, "used": sw.used, "percent": sw.percent},
        }

    def _disks(self) -> list[dict[str, Any]]:
        out = []
        for part in psutil.disk_partitions(all=False):
            if part.fstype in _SKIP_FSTYPES or part.mountpoint.startswith("/snap"):
                continue
            try:
                usage = psutil.disk_usage(part.mountpoint)
            except OSError:
                continue
            out.append(
                {
                    "device": part.device,
                    "mountpoint": part.mountpoint,
                    "fstype": part.fstype,
                    "readonly": "ro" in part.opts.split(","),
                    "total": usage.total,
                    "used": usage.used,
                    "free": usage.free,
                    "percent": usage.percent,
                }
            )
        return out

    def _disk_io(self, now: float) -> list[dict[str, Any]]:
        out = []
        counters = psutil.disk_io_counters(perdisk=True) or {}
        # Only whole disks (top-level /sys/block entries); partitions would
        # double-count their parent's traffic.
        try:
            whole = {e.name for e in Path("/sys/block").iterdir()}
        except OSError:
            whole = set(counters)
        for name, c in counters.items():
            if name not in whole or name.startswith(_SKIP_DISK_PREFIXES):
                continue
            busy = getattr(c, "busy_time", None)
            busy_rate = (
                self._rates.rate(f"disk.{name}.busy", busy, now)
                if busy is not None
                else None
            )
            out.append(
                {
                    "device": name,
                    "read_bps": self._rates.rate(f"disk.{name}.rb", c.read_bytes, now),
                    "write_bps": self._rates.rate(
                        f"disk.{name}.wb", c.write_bytes, now
                    ),
                    "read_iops": self._rates.rate(f"disk.{name}.rc", c.read_count, now),
                    "write_iops": self._rates.rate(
                        f"disk.{name}.wc", c.write_count, now
                    ),
                    # busy_time is in ms; ms-per-second / 10 = percent.
                    "busy_percent": (
                        min(busy_rate / 10, 100.0) if busy_rate is not None else None
                    ),
                    "read_total": c.read_bytes,
                    "write_total": c.write_bytes,
                }
            )
        return out

    def _network(self, now: float) -> list[dict[str, Any]]:
        counters = psutil.net_io_counters(pernic=True)
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
        out = []
        for name, c in counters.items():
            st = stats.get(name)
            out.append(
                {
                    "name": name,
                    "is_up": st.isup if st else None,
                    "speed_mbps": st.speed if st else None,
                    "mtu": st.mtu if st else None,
                    "addresses": [
                        {"family": a.family.name, "address": a.address}
                        for a in addrs.get(name, [])
                        if a.family.name in {"AF_INET", "AF_INET6", "AF_PACKET"}
                    ],
                    "rx_bps": self._rates.rate(f"net.{name}.rx", c.bytes_recv, now),
                    "tx_bps": self._rates.rate(f"net.{name}.tx", c.bytes_sent, now),
                    "rx_total": c.bytes_recv,
                    "tx_total": c.bytes_sent,
                    "errors_in": c.errin,
                    "errors_out": c.errout,
                    "drops_in": c.dropin,
                    "drops_out": c.dropout,
                }
            )
        return out

    def _processes(self) -> dict[str, Any]:
        procs = []
        status_counts: dict[str, int] = {}
        # process_iter caches Process objects between calls, so cpu_percent is
        # measured over the sample interval rather than returning 0.0.
        for proc in psutil.process_iter(
            [
                "pid",
                "name",
                "username",
                "status",
                "cpu_percent",
                "memory_percent",
                "memory_info",
            ]
        ):
            info = proc.info
            status_counts[info["status"]] = status_counts.get(info["status"], 0) + 1
            mem = info.get("memory_info")
            procs.append(
                {
                    "pid": info["pid"],
                    "name": info["name"],
                    "user": info["username"],
                    "status": info["status"],
                    "cpu_percent": info["cpu_percent"] or 0.0,
                    "memory_percent": round(info["memory_percent"] or 0.0, 2),
                    "rss": mem.rss if mem else None,
                }
            )
        return {
            "total": len(procs),
            "by_status": status_counts,
            "top_cpu": sorted(procs, key=lambda p: p["cpu_percent"], reverse=True)[
                :TOP_N_PROCESSES
            ],
            "top_memory": sorted(
                procs, key=lambda p: p["memory_percent"], reverse=True
            )[:TOP_N_PROCESSES],
        }
