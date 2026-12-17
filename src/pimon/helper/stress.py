"""Hardware stress test: push each area to within 1% of its rated maximum.

Targets come from the node's own hardware (the same sources the agent's
node card uses): core count and maximum CPU clock, total RAM, the root block
device, and the default-route network interface and its link speed.

| area    | load                         | pass if, averaged over the hold     |
|---------|------------------------------|-------------------------------------|
| cpu     | stress-ng on every core      | each core >= 99% busy and the clock |
|         |                              | >= 99% of its maximum               |
| memory  | stress-ng vm, written+verified| >= 99% of RAM in use, no errors    |
| storage | fio seq/random read/write    | root device busy >= 99% of the time |
| network | iperf3 to a peer, both ways  | >= 99% of the achievable TCP rate   |
|         |                              | (link speed less protocol overhead) |
| burn-in | all of the above at once     | each area as above                  |

Temperature and supply voltage are watched throughout: the run stops at the
rated limit (85 C by default) or on under-voltage, and the report records
peak temperature, lowest clock and any throttling.

Runs as the transient unit `pimon-stress.service` with OOMScoreAdjust=1000,
so at 99% memory the kernel kills the stressor before any real service.
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from pimon.agent.hardware import decode_revision, read_text
from pimon.agent.vcgencmd import decode_throttled, parse_throttled
from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig, StressConfig
from pimon.helper.deploy import UNIT as DEPLOY_UNIT
from pimon.helper.deploy import _read_json, _write_json
from pimon.helper.osupdate import APT_ENV, APT_OPTS, CATALOGUE_UNIT
from pimon.helper.osupdate import UNIT as OS_UNIT
from pimon.helper.protocol import HelperError

log = logging.getLogger("pimon.helper.stress")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
UNIT = "pimon-stress.service"
AREAS = ("cpu", "memory", "storage", "network")
TOOLS = {"stress-ng": "stress-ng", "fio": "fio", "iperf3": "iperf3"}
TARGET = 0.99
# Memory is steered to this, a little above TARGET: the kernel keeps
# reclaiming (zram swap, cache) under pressure, so aiming at exactly 99%
# leaves the average just under it.
MEM_SETPOINT = 0.993
TOPUP_MAX = 256 << 20  # largest single top-up
TOPUP_SETTLE_S = 10  # let a top-up claim its memory before judging again
RAMP_S = 15  # load settles before the hold window is measured
BURNIN_RAMP_S = 30  # filling RAM alongside every other load takes longer
NICE = ["nice", "-n", "19"]  # burn-in: CPU and memory loads yield to the rest
MIN_HOLD_S, MAX_HOLD_S = 60, 3600
MAX_BURNIN_S = 4 * 3600
LOG_TAIL_BYTES = 24_000
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62})(?:\.[A-Za-z0-9-]{1,63})*$")


def _now() -> float:
    return time.time()


def _set_oom_score(value: int) -> None:
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text(str(value))


def _oom_victim() -> None:
    """preexec_fn for load generators: first in line for the OOM killer."""
    _set_oom_score(1000)


def valid_peer(peer: Any) -> str | None:
    if peer in (None, ""):
        return None
    if not isinstance(peer, str) or len(peer) > 253:
        raise HelperError("invalid", "peer must be a host name or IP address")
    with contextlib.suppress(ValueError):
        return str(ipaddress.ip_address(peer))
    if not _HOST_RE.match(peer):
        raise HelperError("invalid", "peer must be a host name or IP address")
    return peer


# ---------------------------------------------------------------- hardware


def tcp_efficiency(mtu: int) -> float:
    """Share of an Ethernet link TCP payload can use: IPv4+TCP+timestamps
    (52 B) out of each frame on the wire (MTU + 38 B framing)."""
    return (mtu - 52) / (mtu + 38)


def bidir_efficiency(mtu: int) -> float:
    """Share of one direction left for data when both directions are busy:
    each direction also carries the other's ACKs, about one minimum frame
    (84 B on the wire) per two full data frames."""
    frame = mtu + 38
    return 2 * frame / (2 * frame + 84)


def _meminfo() -> dict[str, int]:
    out = {}
    for line in (read_text("/proc/meminfo") or "").splitlines():
        key, _, rest = line.partition(":")
        with contextlib.suppress(ValueError, IndexError):
            out[key] = int(rest.split()[0]) * 1024
    return out


def _oom_kills() -> int | None:
    """How many processes the kernel's OOM killer has killed since boot.
    stress-ng restarts a killed worker, so its exit can't be seen: count here."""
    for line in (read_text("/proc/vmstat") or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "oom_kill":
            with contextlib.suppress(ValueError):
                return int(value)
    return None


def _root_block_device() -> str | None:
    """Whole-disk name (mmcblk0, sda, nvme0n1) holding the root filesystem."""
    dev = os.stat("/").st_dev
    path = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}")
    try:
        real = path.resolve(strict=True)
    except OSError:
        return None
    return real.parent.name if (real / "partition").exists() else real.name


def _default_iface() -> str | None:
    for line in (read_text("/proc/net/route") or "").splitlines()[1:]:
        fields = line.split()
        if len(fields) > 2 and fields[1] == "00000000":
            return fields[0]
    return None


def _wifi_bitrate(iface: str) -> float | None:
    if not shutil.which("iw"):
        return None
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        out = subprocess.run(
            ["iw", "dev", iface, "link"], capture_output=True, text=True, timeout=5
        ).stdout
        m = re.search(r"tx bitrate:\s*([\d.]+)\s*MBit/s", out)
        if m:
            return float(m.group(1))
    return None


def _max_link_mbps(iface: str) -> int | None:
    """Fastest speed the port supports (ethtool's "Supported link modes"), so
    a link that came up slow against a switch is measured against what the
    hardware can do rather than what it happened to negotiate."""
    if not shutil.which("ethtool"):
        return None
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        out = subprocess.run(
            ["ethtool", iface], capture_output=True, text=True, timeout=5
        ).stdout
        m = re.search(r"Supported link modes:(.*?)\n\s*Supported pause", out, re.S)
        speeds = [int(x) for x in re.findall(r"(\d+)base", m.group(1))] if m else []
        return max(speeds, default=None)
    return None


def rated() -> dict[str, Any]:
    """The node's rated maxima, from the same sources as the node card."""
    revision = None
    for line in (read_text("/proc/cpuinfo") or "").splitlines():
        if line.lower().startswith("revision"):
            revision = decode_revision(line.split(":", 1)[1].strip())
    max_khz = read_text("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
    mem = _meminfo()
    iface = _default_iface()
    net: dict[str, Any] = {"iface": iface}
    if iface:
        base = Path("/sys/class/net") / iface
        wireless = (base / "wireless").exists() or (base / "phy80211").exists()
        mtu = int(read_text(base / "mtu") or 1500)
        net.update(wireless=wireless, mtu=mtu)
        if wireless:
            net["link_mbps"] = _wifi_bitrate(iface)
            net["achievable_mbps"] = None  # no meaningful rating on Wi-Fi
        else:
            speed = read_text(base / "speed")
            link = int(speed) if speed and speed.lstrip("-").isdigit() else -1
            net["link_mbps"] = link if link > 0 else None
            port = _max_link_mbps(iface)
            net["max_link_mbps"] = port
            rate = max(port or 0, link)
            net["achievable_mbps"] = (
                round(rate * tcp_efficiency(mtu), 1) if rate > 0 else None
            )
    return {
        "model": read_text("/proc/device-tree/model"),
        "board_memory_mb": (revision or {}).get("memory_mb"),
        "cores": os.cpu_count() or 1,
        "max_freq_mhz": int(max_khz) // 1000 if max_khz else None,
        "mem_total": mem.get("MemTotal"),
        "block_device": _root_block_device(),
        "net": net,
        "temp_limit_c": None,  # filled in from config
    }


# ---------------------------------------------------------------- sampling


class Sampler(threading.Thread):
    """One sample a second; flags an abort on over-temperature/under-voltage."""

    def __init__(self, temp_limit: float, block: str | None, live: Callable) -> None:
        super().__init__(name="stress-sampler", daemon=True)
        self.temp_limit = temp_limit
        self.block = block
        self.live = live
        self.samples: list[dict[str, Any]] = []
        self.phase = "starting"
        self.abort: str | None = None
        self.stop_event = threading.Event()
        self._prev_cpu: list[tuple[int, int]] | None = None
        self._prev_io: tuple[float, int] | None = None

    @staticmethod
    def _cpu_times() -> list[tuple[int, int]]:
        out = []
        for line in (read_text("/proc/stat") or "").splitlines():
            if line.startswith("cpu") and line[3:4].isdigit():
                v = [int(x) for x in line.split()[1:9]]
                idle = v[3] + v[4]
                out.append((sum(v) - idle, sum(v)))
        return out

    def _io_ticks(self) -> int | None:
        for line in (read_text("/proc/diskstats") or "").splitlines():
            f = line.split()
            if len(f) > 12 and f[2] == self.block:
                return int(f[12])  # ms spent doing I/O
        return None

    @staticmethod
    def _throttled() -> int | None:
        if not shutil.which("vcgencmd"):
            return None
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run(
                ["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=3
            ).stdout
            return parse_throttled(out)
        return None

    def sample(self) -> dict[str, Any]:
        now = time.monotonic()
        cpu = self._cpu_times()
        per_core = None
        if self._prev_cpu and len(self._prev_cpu) == len(cpu):
            per_core = [
                round(100 * (b1 - b0) / (t1 - t0), 1) if t1 > t0 else 0.0
                for (b0, t0), (b1, t1) in zip(self._prev_cpu, cpu, strict=True)
            ]
        self._prev_cpu = cpu
        busy = None
        ticks = self._io_ticks() if self.block else None
        if ticks is not None:
            if self._prev_io:
                dt = (now - self._prev_io[0]) * 1000
                busy = round(min(100.0, 100 * (ticks - self._prev_io[1]) / dt), 1)
            self._prev_io = (now, ticks)
        mem = _meminfo()
        total, avail = mem.get("MemTotal"), mem.get("MemAvailable")
        temp = read_text("/sys/class/thermal/thermal_zone0/temp")
        freq = read_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
        throttled = self._throttled()
        return {
            "t": _now(),
            "phase": self.phase,
            "cpu": per_core,
            "freq_mhz": int(freq) // 1000 if freq else None,
            "temp_c": round(int(temp) / 1000, 1) if temp else None,
            "mem_used_pct": (
                round(100 * (total - avail) / total, 2)
                if total and avail is not None
                else None
            ),
            "disk_busy_pct": busy,
            "throttled": throttled,
        }

    def run(self) -> None:
        while not self.stop_event.wait(1.0):
            s = self.sample()
            if s["cpu"] is None:
                continue
            self.samples.append(s)
            if s["temp_c"] is not None and s["temp_c"] >= self.temp_limit:
                self.abort = (
                    f"temperature reached {s['temp_c']} C "
                    f"(limit {self.temp_limit:g} C)"
                )
            if s["throttled"] is not None and s["throttled"] & 1:
                self.abort = "under-voltage detected: the power supply cannot keep up"
            self.live(s)

    def window(self, phase: str, skip_s: float = RAMP_S) -> list[dict[str, Any]]:
        mine = [s for s in self.samples if s["phase"] == phase]
        if not mine:
            return []
        start = mine[0]["t"] + skip_s
        held = [s for s in mine if s["t"] >= start]
        return held or mine


def _median(values: list[float]) -> float | None:
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    mid = len(values) // 2
    m = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2
    return round(m, 2)


def _mean(values: list[float]) -> float | None:
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 2) if values else None


def cpu_result(samples: list[dict[str, Any]], max_mhz: int | None) -> dict[str, Any]:
    cores = [s["cpu"] for s in samples if s["cpu"]]
    per_core = (
        [_mean([c[i] for c in cores]) for i in range(len(cores[0]))] if cores else []
    )
    freqs = [s["freq_mhz"] for s in samples if s["freq_mhz"]]
    mean_freq = _mean(freqs)
    worst = min(per_core) if per_core else None
    freq_pct = round(100 * mean_freq / max_mhz, 2) if mean_freq and max_mhz else None
    ok = (
        worst is not None
        and worst >= 100 * TARGET
        and (freq_pct is None or freq_pct >= 100 * TARGET)
    )
    return {
        "status": "pass" if ok else "fail",
        "target": f">= {100 * TARGET:g}% busy on every core at >= {100 * TARGET:g}% of "
        f"{max_mhz or '?'} MHz",
        "achieved": (
            f"lowest core {worst}% busy, clock {freq_pct}% of max"
            if worst is not None
            else "no samples"
        ),
        "metrics": {
            "per_core_pct": per_core,
            "mean_freq_mhz": mean_freq,
            "min_freq_mhz": min(freqs) if freqs else None,
            "freq_pct": freq_pct,
        },
    }


def memory_result(
    samples: list[dict[str, Any]], rc: int | None, killed: int = 0
) -> dict[str, Any]:
    used = _mean([s["mem_used_pct"] for s in samples])
    median = _median([s["mem_used_pct"] for s in samples])
    peak = max((s["mem_used_pct"] or 0 for s in samples), default=None)
    low = min((s["mem_used_pct"] for s in samples if s["mem_used_pct"]), default=None)
    # A killed main worker exits -9; that is the kernel, not a memory error.
    errors = rc not in (0, None, -9)
    ok = used is not None and used >= 100 * TARGET and not errors
    return {
        "status": "pass" if ok else "fail",
        "target": f">= {100 * TARGET:g}% of RAM in use, written and verified",
        "achieved": f"{used}% in use (low {low}%, peak {peak}%)"
        + (f"; the kernel killed {killed} worker(s), out of memory" if killed else "")
        + ("; stress-ng reported errors (see log)" if errors else ""),
        "metrics": {
            "mean_used_pct": used,
            "median_used_pct": median,
            "low_used_pct": low,
            "peak_used_pct": peak,
            "workers_killed": killed,
            "stress_ng_rc": rc,
        },
    }


def storage_result(
    samples: list[dict[str, Any]], fio: dict[str, dict[str, float]]
) -> dict[str, Any]:
    busy = _mean([s["disk_busy_pct"] for s in samples])
    ok = busy is not None and busy >= 100 * TARGET
    return {
        "status": "pass" if ok else "fail",
        "target": f"device busy >= {100 * TARGET:g}% of the time",
        "achieved": f"{busy}% busy" if busy is not None else "device not found",
        "metrics": {"mean_busy_pct": busy, **fio},
    }


def network_result(
    results: dict[str, float | None],
    net: dict[str, Any],
    error: str | None,
    both_ways: bool = False,
) -> dict[str, Any]:
    achievable = net.get("achievable_mbps")
    if both_ways and achievable is not None:
        # Measured on pi-dns1 with nothing else running: 930 up, 923 down.
        achievable = round(achievable * bidir_efficiency(net.get("mtu") or 1500), 1)
    if error:
        return {"status": "skipped", "target": "", "achieved": error, "metrics": {}}
    worst = min((v for v in results.values() if v is not None), default=None)
    if achievable is None:
        return {
            "status": "info",
            "target": "no rated TCP rate for this link (Wi-Fi or unknown speed)",
            "achieved": ", ".join(f"{k} {v} Mbit/s" for k, v in results.items()),
            "metrics": {**results, "link_mbps": net.get("link_mbps")},
        }
    pct = round(100 * worst / achievable, 2) if worst is not None else None
    ok = pct is not None and pct >= 100 * TARGET
    link, port = net.get("link_mbps"), net.get("max_link_mbps")
    slow = bool(link and port and link < port)
    return {
        "status": "pass" if ok else "fail",
        "target": f">= {100 * TARGET:g}% of {achievable} Mbit/s achievable "
        + ("each way with both directions busy " if both_ways else "")
        + f"({port or link} Mbit/s port, MTU {net.get('mtu')})",
        "achieved": ", ".join(f"{k} {v} Mbit/s" for k, v in results.items())
        + (f" (worst {pct}%)" if pct is not None else "")
        + (
            f"; link negotiated at only {link} Mbit/s: check the cable and "
            "switch port"
            if slow
            else ""
        ),
        "metrics": {**results, "worst_pct": pct, "achievable_mbps": achievable},
    }


def parse_fio(text: str) -> dict[str, float]:
    try:
        job = json.loads(text[text.index("{") :])["jobs"][0]
    except (ValueError, KeyError, IndexError):
        return {}
    out = {}
    for side in ("read", "write"):
        if job[side]["io_bytes"]:
            out["mb_s"] = round(job[side]["bw"] / 1024, 1)
            out["iops"] = round(job[side]["iops"])
            out["lat_ms"] = round(job[side]["clat_ns"]["mean"] / 1e6, 2)
    return out


def parse_iperf(text: str) -> tuple[float | None, str | None]:
    try:
        data = json.loads(text)
    except ValueError:
        return None, "iperf3 gave no result"
    if data.get("error"):
        return None, data["error"]
    end = data.get("end", {})
    sums = end.get("sum_received") or end.get("sum") or {}
    bps = sums.get("bits_per_second")
    return (round(bps / 1e6, 1) if bps else None), None


def parse_iperf_bidir(text: str) -> tuple[dict[str, float | None], str | None]:
    """An --bidir run: upload is what the server received, download what this
    end received (iperf3 reports the reverse half as *_bidir_reverse)."""
    try:
        end = json.loads(text).get("end", {})
    except (ValueError, AttributeError):
        return {}, "iperf3 gave no result"
    up, err = parse_iperf(text)
    if err:
        return {}, err
    rev = (end.get("sum_received_bidir_reverse") or {}).get("bits_per_second")
    return {"upload": up, "download": round(rev / 1e6, 1) if rev else None}, None


def burnin_result(res: dict[str, dict[str, Any]], throttled: int = 0) -> dict[str, Any]:
    """A stability soak: every load runs flat out together for the whole
    burn-in. The areas share the cores, the memory bus and RAM itself, so
    they can't each reach their solo maximum at once (on pi-dns1 the network
    fell to 38-76% while RAM was held at 99%); the solo phases rate each
    area. The burn-in passes if the Pi stays sound under the combined load:
    clock held at its maximum, no throttling, memory held at the target
    (a dip while a killed worker refills is allowed) with no verification
    errors. Storage and network are measured and reported, not scored."""
    out = {k: dict(v) for k, v in res.items()}
    problems = []
    clock = res["cpu"]["metrics"]["freq_pct"]
    if clock is not None and clock < 100 * TARGET:
        problems.append(f"clock fell to {clock}% of max")
    out["cpu"]["status"] = "pass" if clock is None or clock >= 100 * TARGET else "fail"
    mem = res.get("memory")
    if mem:
        m = mem["metrics"]
        held = m.get("median_used_pct")
        errors = m.get("stress_ng_rc") not in (0, None, -9)
        if errors:
            problems.append("memory verification errors")
        if held is None or held < 100 * TARGET:
            problems.append(f"memory held at only {held}%")
        out["memory"]["status"] = (
            "fail" if errors or not held or held < 100 * TARGET else "pass"
        )
    flags = decode_throttled(throttled & 0xF)["flags"]
    for flag, what in (
        ("under_voltage", "under-voltage"),
        ("throttled", "throttling"),
        ("arm_freq_capped", "clock capped"),
        ("soft_temp_limit", "soft temperature limit"),
    ):
        if flags.get(flag):
            problems.append(what)
    for k in ("storage", "network"):
        if k in out and out[k]["status"] in ("pass", "fail"):
            out[k]["status"] = "info"
    parts = []
    for k, v in out.items():
        note = " (measured, not scored)" if k in ("storage", "network") else ""
        if k == "memory" and v["metrics"].get("median_used_pct") is not None:
            note = f" (held at {v['metrics']['median_used_pct']}% median)"
        parts.append(f"{k}: {v['achieved']}{note}")
    return {
        "status": "fail" if problems else "pass",
        "target": "stable with every load at once: clock >= 99% of max, no "
        "throttling, RAM held >= 99% with no errors",
        "achieved": "; ".join(parts)
        + (f" -- problems: {', '.join(problems)}" if problems else ""),
        "metrics": {k: v["metrics"] for k, v in out.items()},
        "areas": {k: v["status"] for k, v in out.items()},
    }


# ---------------------------------------------------------------- the tester


class StressTester:
    def __init__(
        self,
        cfg: StressConfig,
        runner: Runner,
        config_path: Path = DEFAULT_CONFIG_PATH,
    ) -> None:
        self.cfg = cfg
        self._run_cmd = runner
        self.config_path = config_path
        self._stopping = threading.Event()

    @property
    def state_file(self) -> Path:
        return self.cfg.state_dir / "state.json"

    @property
    def live_file(self) -> Path:
        return self.cfg.state_dir / "live.json"

    @property
    def log_file(self) -> Path:
        return self.cfg.state_dir / "stress.log"

    def _active(self, unit: str) -> bool:
        try:
            proc = self._run_cmd(["systemctl", "is-active", unit], 10.0)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HelperError("failed", f"systemctl failed: {exc}") from exc
        return proc.stdout.strip() in ("active", "activating", "reloading")

    def running(self) -> bool:
        return self._active(UNIT)

    def _log_tail(self) -> str:
        try:
            with self.log_file.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - LOG_TAIL_BYTES))
                data = fh.read().decode("utf-8", "replace")
        except OSError:
            return ""
        return data if size <= LOG_TAIL_BYTES else "…" + data.split("\n", 1)[-1]

    # ------------------------------------------------------------ helper ops

    def status(self) -> dict[str, Any]:
        r = rated()
        r["temp_limit_c"] = self.cfg.temp_limit_c
        return {
            "configured": True,
            "rated": r,
            "defaults": {
                "hold_s": self.cfg.hold_s,
                "burnin_s": self.cfg.burnin_s,
                "peer": self.cfg.peer,
                "port": self.cfg.port,
            },
            "tools": {t: bool(shutil.which(t)) for t in TOOLS},
            "running": self.running(),
            "job": _read_json(self.state_file),
            "live": _read_json(self.live_file),
            "log": self._log_tail(),
        }

    def start(self, request: dict[str, Any]) -> dict[str, Any]:
        areas = request.get("areas")
        if (
            not isinstance(areas, list)
            or not areas
            or not all(a in AREAS for a in areas)
        ):
            raise HelperError(
                "invalid", f"areas must be a list from {', '.join(AREAS)}"
            )
        areas = [a for a in AREAS if a in areas]
        hold_s = request.get("hold_s", self.cfg.hold_s)
        burnin_s = request.get("burnin_s", self.cfg.burnin_s)
        if not isinstance(hold_s, int) or not MIN_HOLD_S <= hold_s <= MAX_HOLD_S:
            raise HelperError(
                "invalid", f"hold_s must be {MIN_HOLD_S}-{MAX_HOLD_S} seconds"
            )
        if not isinstance(burnin_s, int) or not (
            burnin_s == 0 or MIN_HOLD_S <= burnin_s <= MAX_BURNIN_S
        ):
            raise HelperError(
                "invalid", f"burnin_s must be 0 or {MIN_HOLD_S}-{MAX_BURNIN_S} seconds"
            )
        peer = valid_peer(request.get("peer", self.cfg.peer))
        if "network" in areas and not peer:
            raise HelperError(
                "invalid", "the network test needs a peer running iperf3 -s"
            )
        for unit, what in (
            (UNIT, "a stress test"),
            (OS_UNIT, "an OS update job"),
            (DEPLOY_UNIT, "a pimon deploy"),
            (CATALOGUE_UNIT, "a catalogue install or removal"),
        ):
            if self._active(unit):
                raise HelperError("conflict", f"{what} is running")
        total = len(areas) * (hold_s + RAMP_S) + (
            burnin_s + BURNIN_RAMP_S if burnin_s else 0
        )
        job = {
            "areas": areas,
            "hold_s": hold_s,
            "burnin_s": burnin_s,
            "peer": peer,
            "status": "starting",
            "phase": "launching",
            "started": _now(),
            "expected_s": total,
        }
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_json(self.state_file, job)
        with contextlib.suppress(OSError):
            self.live_file.unlink()
        cmd = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            "--description=pimon stress test",
            "--property=OOMScoreAdjust=1000",
            f"--property=RuntimeMaxSec={total + 1200}",
            "--",
            sys.executable,
            "-m",
            "pimon.helper.stress",
            "--config",
            str(self.config_path),
            "--areas",
            ",".join(areas),
            "--hold",
            str(hold_s),
            "--burnin",
            str(burnin_s),
            *(["--peer", peer] if peer else []),
        ]
        proc = self._run_cmd(cmd, 30.0)
        if proc.returncode != 0:
            job.update(
                status="failed", error="could not start the test", finished=_now()
            )
            _write_json(self.state_file, job)
            raise HelperError(
                "failed",
                "could not start the stress test",
                {"output": (proc.stderr or proc.stdout).strip()},
            )
        log.info("stress test started: %s", ", ".join(areas))
        return job

    def stop(self) -> dict[str, Any]:
        if not self.running():
            raise HelperError("conflict", "no stress test is running")
        proc = self._run_cmd(["systemctl", "stop", "--no-block", UNIT], 30.0)
        if proc.returncode != 0:
            raise HelperError(
                "failed", "could not stop the test", {"output": proc.stderr.strip()}
            )
        return {"stopping": True}

    # ------------------------------------------------------------ the job

    def run_job(
        self, areas: list[str], hold_s: int, burnin_s: int, peer: str | None
    ) -> int:
        job = _read_json(self.state_file) or {"started": _now()}
        r = rated()
        r["temp_limit_c"] = self.cfg.temp_limit_c
        job.update(status="running", rated=r, results={}, error=None)
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # `systemctl stop` sends SIGTERM: finish cleanly and keep the results.
        with contextlib.suppress(ValueError):  # not the main thread (tests)
            signal.signal(signal.SIGTERM, lambda *_: self._stopping.set())
        # The unit starts everything at OOMScoreAdjust=1000; the controller
        # steps out of the line so a report is always written.
        _set_oom_score(0)
        workdir = self.cfg.work_dir / "pimon-stress"
        procs: list[subprocess.Popen] = []

        with self.log_file.open("w") as logfh:

            def say(msg: str) -> None:
                logfh.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
                logfh.flush()

            def save() -> None:
                _write_json(self.state_file, job)

            def live(sample: dict[str, Any]) -> None:
                _write_json(self.live_file, sample)

            sampler = Sampler(self.cfg.temp_limit_c, r["block_device"], live)

            def phase(name: str) -> None:
                sampler.phase = name
                job["phase"] = name
                job["phase_started"] = _now()
                save()
                say(f"== {name}")

            def wind_down() -> None:
                """The hold is over: workers now exit and free what they held,
                which must not count against the area's score."""
                sampler.phase = f"{sampler.phase}:wind-down"

            def spawn(cmd: list[str]) -> subprocess.Popen:
                say("$ " + " ".join(cmd))
                p = subprocess.Popen(
                    cmd,
                    stdout=logfh,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    preexec_fn=_oom_victim,  # noqa: PLW1509 - no threads touch fork state
                )
                procs.append(p)
                return p

            def capture(cmd: list[str]) -> subprocess.Popen:
                say("$ " + " ".join(cmd))
                p = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=logfh,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    start_new_session=True,
                    preexec_fn=_oom_victim,  # noqa: PLW1509
                )
                procs.append(p)
                return p

            def wait(
                seconds: float,
                *watch: subprocess.Popen,
                every: Callable[[float], None] | None = None,
            ) -> None:
                """Sleep through a phase, bailing out on stop/abort; call
                `every(seconds_left)` every few seconds while it runs."""
                end = time.monotonic() + seconds
                next_tick = time.monotonic() + 3
                while time.monotonic() < end:
                    if every and time.monotonic() >= next_tick:
                        # From now, not the last tick: a slow tick must not
                        # be followed by a burst of catch-up ones.
                        next_tick = time.monotonic() + 3
                        every(end - time.monotonic())
                    if self._stopping.is_set():
                        raise _Stop("stopped from the dashboard")
                    if sampler.abort:
                        raise _Stop(sampler.abort)
                    if watch and all(p.poll() is not None for p in watch):
                        return
                    time.sleep(0.5)

            def kill_all() -> None:
                for p in procs:
                    if p.poll() is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(p.pid, signal.SIGTERM)
                for p in procs:
                    try:
                        p.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(p.pid, signal.SIGKILL)
                procs.clear()

            def vm_bytes_total(workers: int) -> int:
                mem = _meminfo()
                total, avail = mem["MemTotal"], mem["MemAvailable"]
                # Leave 1% of RAM (less a margin for page tables and stress-ng
                # itself) so the total in use lands just above 99%.
                want = avail - int(total * (1 - MEM_SETPOINT))
                return max(workers * (64 << 20), want)

            # In the burn-in the CPU and memory loads run at nice 19: the
            # cores stay 100% busy, but iperf3 and fio get a core the moment
            # they need one (at nice 0 the network managed 434 of 941 Mbit/s).
            niced: list[str] = []

            def vm_cmd(
                workers: int, nbytes: int, t: int, quiet: bool = False
            ) -> list[str]:
                return [*niced, "stress-ng", "--vm", str(workers),
                        "--vm-bytes", str(nbytes),
                        "--vm-keep", "--vm-locked", "--verify", "--timeout", f"{t}s",
                        # A killed top-up stays dead (--oomable) instead of
                        # being restarted into the same shortage.
                        *(["--oomable", "--quiet"] if quiet
                          else ["--metrics-brief"])]  # fmt: skip

            def memory_topper(
                t: int, main: subprocess.Popen
            ) -> tuple[Callable[[float], None], list, dict[str, int]]:
                """Hold RAM at the target: the kernel answers the first fill by
                swapping other processes out to zram and dropping cache, which
                frees memory again, so keep adding to it for the whole hold.

                Damped, because under burn-in load a new worker takes seconds
                to claim its memory: after each top-up, wait for it to land
                before judging again, and add at most TOPUP_MAX at a time. If
                the kernel kills workers (out of memory), aim a little lower
                each time instead of refilling into the same wall."""
                extra: list[subprocess.Popen] = []
                st = {"killed": 0, "aim_permille": round(MEM_SETPOINT * 1000)}
                quiet_until = [time.monotonic() + 6]  # let the first fill land
                gone: set[int] = set()
                oom_seen = [_oom_kills()]
                last_used: list[float | None] = [None]

                def killed_now(left: float) -> int:
                    exited = 0
                    for q in [main, *extra]:
                        # Exited well before the end: killed by the kernel.
                        if q.pid not in gone and q.poll() is not None and left > 10:
                            gone.add(q.pid)
                            exited += 1
                    oom = _oom_kills()
                    counted = 0
                    if oom is not None and oom_seen[0] is not None:
                        counted = max(0, oom - oom_seen[0])
                    oom_seen[0] = oom
                    return max(exited, counted)

                def top_up(left: float) -> None:
                    now = time.monotonic()
                    kills = killed_now(left)
                    if kills:
                        st["killed"] += kills
                        st["aim_permille"] = max(
                            round(TARGET * 1000) + 1, st["aim_permille"] - 2 * kills
                        )
                        # stress-ng restarts a killed worker, which claims its
                        # memory again: make room for it by giving back the
                        # newest top-up rather than fighting over the same RAM.
                        shed = next(
                            (q for q in reversed(extra) if q.poll() is None), None
                        )
                        if shed is not None:
                            with contextlib.suppress(ProcessLookupError):
                                os.killpg(shed.pid, signal.SIGTERM)
                            gone.add(shed.pid)
                        say(
                            f"memory: the kernel killed {kills} stress worker(s) "
                            f"(out of memory); now aiming at "
                            f"{st['aim_permille'] / 10}%"
                            + ("; gave back the last top-up" if shed else "")
                        )
                        quiet_until[0] = now + TOPUP_SETTLE_S
                    mem = _meminfo()
                    total, avail = mem["MemTotal"], mem["MemAvailable"]
                    used = (total - avail) / total
                    # Still climbing (a fill or a restarted worker claiming its
                    # memory): judge once it levels out, not part-way up.
                    rising = last_used[0] is not None and used - last_used[0] > 0.003
                    last_used[0] = used
                    if rising or now < quiet_until[0] or left < 8 or len(extra) >= 40:
                        return
                    short = avail - int(total * (1 - st["aim_permille"] / 1000))
                    if short < 4 << 20:
                        return
                    add = min(short, TOPUP_MAX)
                    say(f"memory: {100 * used:.2f}% in use, adding {add >> 20} MiB")
                    extra.append(spawn(vm_cmd(1, add, int(left), quiet=True)))
                    quiet_until[0] = now + TOPUP_SETTLE_S

                return top_up, extra, st

            def vm_rc(main: subprocess.Popen, extra: list) -> int | None:
                """stress-ng's exit code; a top-up worker counts only for a
                verification failure (2), not for being OOM-killed."""
                rc = main.wait(timeout=60) if main.poll() is None else main.returncode
                bad = [q.wait(timeout=60) for q in extra]
                return rc or next((b for b in bad if b == 2), 0)

            def stress_cpu(t: int) -> subprocess.Popen:
                return spawn(
                    [*niced, "stress-ng", "--cpu", "0", "--cpu-method", "all",
                     "--timeout", f"{t}s", "--metrics-brief"]
                )  # fmt: skip

            def stress_vm(t: int, workers: int) -> subprocess.Popen:
                # stress-ng splits --vm-bytes between the workers: pass the total.
                want = vm_bytes_total(workers)
                say(
                    f"memory: {want >> 20} MiB in total over {workers} worker(s) "
                    f"to reach {100 * TARGET:g}% of RAM in use"
                )
                return spawn(vm_cmd(workers, want, t))

            def fio(name: str, rw: str, bs: str, t: int, size: str) -> subprocess.Popen:
                return capture(
                    ["fio", f"--name={name}", f"--filename={workdir / 'fio.dat'}",
                     f"--size={size}", f"--rw={rw}", f"--bs={bs}", "--iodepth=32",
                     "--ioengine=libaio", "--direct=1", "--time_based",
                     f"--runtime={t}", "--output-format=json"]
                )  # fmt: skip

            def iperf(t: int, mode: str) -> subprocess.Popen:
                flags = {"upload": [], "download": ["-R"], "both": ["--bidir"]}[mode]
                return capture(
                    ["iperf3", "-c", str(peer), "-p", str(self.cfg.port), "-t", str(t),
                     "-P", "4", "-J", *flags]
                )  # fmt: skip

            def fio_size() -> str:
                free = shutil.disk_usage(workdir).free
                return f"{max(256, min(1024, free // 4 >> 20))}M"

            def reachable() -> str | None:
                say(f"checking iperf3 server {peer}:{self.cfg.port}")
                try:
                    p = subprocess.run(
                        ["iperf3", "-c", str(peer), "-p", str(self.cfg.port),
                         "-t", "1", "--connect-timeout", "5000", "-J"],
                        capture_output=True, text=True, timeout=30, check=False,
                    )  # fmt: skip
                except subprocess.TimeoutExpired:
                    err = "no answer"
                else:
                    _, err = parse_iperf(p.stdout)
                    if not err and p.returncode:
                        err = f"exit {p.returncode}"
                if not err:
                    return None
                msg = (
                    f"cannot reach iperf3 on {peer}:{self.cfg.port} ({err}); run "
                    f"`iperf3 -s` there and allow TCP {self.cfg.port} in its firewall"
                )
                say(f"network skipped: {msg}")
                return msg

            try:
                sampler.start()
                missing = [t for t in TOOLS if not shutil.which(t)]
                if missing:
                    phase("install tools")
                    rc = subprocess.run(
                        ["apt-get", "-y", *APT_OPTS, "--no-install-recommends",
                         "install", *[TOOLS[t] for t in missing]],
                        stdout=logfh, stderr=subprocess.STDOUT,
                        env={**os.environ, **APT_ENV}, timeout=900, check=False,
                    ).returncode  # fmt: skip
                    if rc:
                        raise HelperError(
                            "failed", f"installing {', '.join(missing)} failed"
                        )
                if {"storage"} & set(areas) or burnin_s:
                    workdir.mkdir(parents=True, exist_ok=True)

                plan = list(areas) + (["burn-in"] if burnin_s else [])
                for area in plan:
                    t = (burnin_s if area == "burn-in" else hold_s) + RAMP_S
                    phase(area)
                    if area == "cpu":
                        p = stress_cpu(t)
                        wait(t, p)
                        wind_down()
                        kill_all()
                        job["results"]["cpu"] = cpu_result(
                            sampler.window("cpu"), r["max_freq_mhz"]
                        )
                    elif area == "memory":
                        p = stress_vm(t, r["cores"])
                        top_up, extra, st = memory_topper(t, p)
                        wait(t, p, every=top_up)
                        wind_down()
                        rc = vm_rc(p, extra)
                        kill_all()
                        job["results"]["memory"] = memory_result(
                            sampler.window("memory"), rc, st["killed"]
                        )
                    elif area == "storage":
                        size, quarter, fio_out = fio_size(), max(10, t // 4), {}
                        for name, rw, bs in (
                            ("seq-write", "write", "1M"),
                            ("seq-read", "read", "1M"),
                            ("rand-read", "randread", "4k"),
                            ("rand-write", "randwrite", "4k"),
                        ):
                            sampler.phase = f"storage:{name}"
                            job["phase"] = f"storage: {name}"
                            save()
                            p = fio(name, rw, bs, quarter, size)
                            out, _ = p.communicate(timeout=quarter + 120)
                            if self._stopping.is_set():
                                raise _Stop("stopped from the dashboard")
                            if sampler.abort:
                                raise _Stop(sampler.abort)
                            fio_out[name] = parse_fio(out or "")
                            say(f"{name}: {fio_out[name]}")
                            procs.clear()
                        samples = [
                            s
                            for name in fio_out
                            for s in sampler.window(f"storage:{name}", skip_s=5)
                        ]
                        job["results"]["storage"] = storage_result(samples, fio_out)
                    elif area == "network":
                        error = reachable()
                        speeds: dict[str, float | None] = {}
                        if not error:
                            for mode in ("upload", "download"):
                                sampler.phase = f"network:{mode}"
                                job["phase"] = f"network: {mode}"
                                save()
                                p = iperf(max(10, t // 2), mode)
                                out, _ = p.communicate(timeout=t + 60)
                                if self._stopping.is_set():
                                    raise _Stop("stopped from the dashboard")
                                if sampler.abort:
                                    raise _Stop(sampler.abort)
                                speeds[mode], err = parse_iperf(out or "")
                                say(f"{mode}: {speeds[mode]} Mbit/s {err or ''}")
                                procs.clear()
                        job["results"]["network"] = network_result(
                            speeds, r["net"], error
                        )
                    else:  # burn-in: everything at once
                        t += BURNIN_RAMP_S - RAMP_S
                        niced[:] = NICE
                        # Four workers, not two: when the kernel does kill
                        # one, a quarter of the fill goes, not half.
                        burn = [stress_cpu(t), stress_vm(t, 4)]
                        fio_p = None
                        if "storage" in areas:
                            fio_p = fio("burn-rw", "randrw", "64k", t, fio_size())
                        net_p, net_err = None, None
                        if "network" in areas:
                            net_err = reachable()
                            if not net_err:
                                net_p = iperf(t, "both")
                        top_up, extra, st = memory_topper(t, burn[1])
                        wait(t, *burn, every=top_up)
                        wind_down()
                        rc = vm_rc(burn[1], extra)
                        niced.clear()
                        win = sampler.window("burn-in", skip_s=BURNIN_RAMP_S)
                        res = {
                            "cpu": cpu_result(win, r["max_freq_mhz"]),
                            "memory": memory_result(win, rc, st["killed"]),
                        }
                        if fio_p:
                            out, _ = fio_p.communicate(timeout=180)
                            res["storage"] = storage_result(win, parse_fio(out or ""))
                        if net_err:
                            res["network"] = network_result({}, r["net"], net_err)
                        if net_p:
                            out, _ = net_p.communicate(timeout=180)
                            both, err = parse_iperf_bidir(out or "")
                            res["network"] = network_result(
                                both, r["net"], err, both_ways=True
                            )
                        kill_all()
                        seen = 0
                        for smp in win:
                            seen |= smp["throttled"] or 0
                        job["results"]["burn-in"] = burnin_result(res, seen)
                    save()
                job["status"] = (
                    "passed"
                    if all(
                        v["status"] in ("pass", "info", "skipped")
                        for v in job["results"].values()
                    )
                    else "failed"
                )
            except _Stop as stop:
                kill_all()
                job.update(status="stopped", error=str(stop))
                say(f"STOPPED: {stop}")
            except HelperError as exc:
                kill_all()
                job.update(status="error", error=exc.message)
                say(f"FAILED: {exc.message}")
            except Exception as exc:  # noqa: BLE001 - always record the outcome
                kill_all()
                job.update(status="error", error=f"unexpected error: {exc}")
                say(f"FAILED: unexpected error: {exc!r}")
            finally:
                sampler.stop_event.set()
                with contextlib.suppress(OSError):
                    shutil.rmtree(workdir)
                job["summary"] = _summary(sampler.samples)
                job.update(phase="done", finished=_now())
                save()
                for area, res in job["results"].items():
                    say(f"{area}: {res['status']}: {res['achieved']}")
                say(f"result: {job['status']}")
        return 0 if job["status"] == "passed" else 1


class _Stop(Exception):
    pass


def _summary(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Whole-run temperature, clock and power findings."""
    temps = [s["temp_c"] for s in samples if s["temp_c"] is not None]
    # Lowest clock *under CPU load*: between phases the governor rightly idles.
    freqs = [
        s["freq_mhz"]
        for s in samples
        if s["freq_mhz"] and s["phase"] in ("cpu", "burn-in")
    ]
    seen = 0
    for s in samples:
        seen |= s["throttled"] or 0
    flags = decode_throttled(seen & 0xF)["flags"] if samples else {}
    return {
        "peak_temp_c": max(temps) if temps else None,
        "min_freq_mhz": min(freqs) if freqs else None,
        "under_voltage": bool(flags.get("under_voltage")),
        "freq_capped": bool(flags.get("arm_freq_capped")),
        "throttled": bool(flags.get("throttled")),
        "soft_temp_limit": bool(flags.get("soft_temp_limit")),
        "samples": len(samples),
    }


def main(argv: list[str] | None = None) -> int:
    from pimon.helper.ops import run_command

    parser = argparse.ArgumentParser(
        prog="pimon-stress", description="pimon stress test"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--areas", required=True)
    parser.add_argument("--hold", type=int, required=True)
    parser.add_argument("--burnin", type=int, default=0)
    parser.add_argument("--peer", default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    cfg = HelperConfig.load(args.config)
    if not cfg.stress.enabled:
        log.error("stress tests are disabled in %s", args.config)
        return 2
    areas = [a for a in args.areas.split(",") if a in AREAS]
    tester = StressTester(cfg.stress, run_command, args.config)
    return tester.run_job(areas, args.hold, args.burnin, valid_peer(args.peer))


if __name__ == "__main__":
    sys.exit(main())
