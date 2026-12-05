from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import pytest

from pimon.helper import stress
from pimon.helper.config import HelperConfig, StressConfig
from pimon.helper.ops import Helper
from pimon.helper.protocol import HelperError
from pimon.helper.stress import (
    StressTester,
    burnin_result,
    cpu_result,
    memory_result,
    network_result,
    parse_fio,
    parse_iperf,
    storage_result,
    tcp_efficiency,
    valid_peer,
)


def _s(**kw: object) -> dict:
    base = {
        "t": 0.0,
        "phase": "x",
        "cpu": [100.0] * 4,
        "freq_mhz": 1800,
        "temp_c": 60.0,
        "mem_used_pct": 50.0,
        "disk_busy_pct": 0.0,
        "throttled": 0,
    }
    return {**base, **kw}


def test_gigabit_achievable_rate() -> None:
    assert round(1000 * tcp_efficiency(1500), 1) == 941.5


def test_cpu_result_needs_every_core_and_full_clock() -> None:
    ok = cpu_result([_s(cpu=[99.6, 99.9, 100.0, 99.2])] * 3, 1800)
    assert ok["status"] == "pass" and ok["metrics"]["freq_pct"] == 100.0
    one_slow = cpu_result([_s(cpu=[100.0, 100.0, 100.0, 97.0])], 1800)
    assert one_slow["status"] == "fail" and "lowest core 97.0%" in one_slow["achieved"]
    throttled = cpu_result([_s(freq_mhz=1800), _s(freq_mhz=1500)], 1800)
    assert throttled["status"] == "fail"
    assert throttled["metrics"]["min_freq_mhz"] == 1500
    assert throttled["metrics"]["freq_pct"] == 91.67


def test_memory_result() -> None:
    assert memory_result([_s(mem_used_pct=99.3)] * 2, 0)["status"] == "pass"
    assert memory_result([_s(mem_used_pct=98.5)], 0)["status"] == "fail"
    bad = memory_result([_s(mem_used_pct=99.5)], 2)
    assert bad["status"] == "fail" and "errors" in bad["achieved"]


def test_storage_result() -> None:
    fio = {"seq-write": {"mb_s": 21.4}}
    ok = storage_result([_s(disk_busy_pct=99.8), _s(disk_busy_pct=100.0)], fio)
    assert ok["status"] == "pass" and ok["metrics"]["seq-write"] == {"mb_s": 21.4}
    assert storage_result([_s(disk_busy_pct=80.0)], {})["status"] == "fail"


def test_network_result() -> None:
    wired = {"link_mbps": 1000, "achievable_mbps": 941.5, "mtu": 1500}
    ok = network_result({"upload": 935.0, "download": 940.1}, wired, None)
    assert ok["status"] == "pass" and ok["metrics"]["worst_pct"] == 99.31
    slow = network_result({"upload": 600.0, "download": 940.0}, wired, None)
    assert slow["status"] == "fail"
    wifi = {"link_mbps": 433.3, "achievable_mbps": None}
    assert network_result({"upload": 120.0}, wifi, None)["status"] == "info"
    assert network_result({}, wired, "cannot reach")["status"] == "skipped"


def test_burnin_ignores_core_share_but_not_clock() -> None:
    res = {
        "cpu": cpu_result([_s(cpu=[70.0] * 4)], 1800),
        "memory": memory_result([_s(mem_used_pct=99.2)], 0),
    }
    assert burnin_result(res)["status"] == "pass"
    res["cpu"] = cpu_result([_s(cpu=[70.0] * 4, freq_mhz=1200)], 1800)
    assert burnin_result(res)["status"] == "fail"


def test_parsers() -> None:
    write = {"io_bytes": 1, "bw": 20480, "iops": 20.4, "clat_ns": {"mean": 1.5e6}}
    fio = {"jobs": [{"read": {"io_bytes": 0}, "write": write}]}
    assert parse_fio("fio-3.36 noise\n" + json.dumps(fio)) == {
        "mb_s": 20.0,
        "iops": 20,
        "lat_ms": 1.5,
    }
    assert parse_fio("garbage") == {}
    ok = {"end": {"sum_received": {"bits_per_second": 941.2e6}}}
    assert parse_iperf(json.dumps(ok)) == (941.2, None)
    assert parse_iperf(json.dumps({"error": "unable to connect"})) == (
        None,
        "unable to connect",
    )


def test_valid_peer() -> None:
    assert valid_peer("stourport") == "stourport"
    assert valid_peer("192.168.1.10") == "192.168.1.10"
    assert valid_peer("") is None
    for bad in ("-c evil", "host;reboot", "a" * 300, 5):
        with pytest.raises(HelperError):
            valid_peer(bad)


class FakeSystemd:
    def __init__(self) -> None:
        self.active: set[str] = set()
        self.ran: list[list[str]] = []

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.ran.append(cmd)
        if cmd[:2] == ["systemctl", "is-active"]:
            on = cmd[2] in self.active
            return subprocess.CompletedProcess(
                cmd, 0 if on else 3, "active\n" if on else "", ""
            )
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def tester(tmp_path: Path) -> StressTester:
    cfg = StressConfig(state_dir=tmp_path / "state", work_dir=tmp_path / "work")
    (tmp_path / "work").mkdir()
    return StressTester(cfg, FakeSystemd())


def test_start_validation_and_launch(tester: StressTester) -> None:
    fake: FakeSystemd = tester._run_cmd  # type: ignore[assignment]
    for req, why in (
        ({"areas": []}, "areas"),
        ({"areas": ["gpu"]}, "areas"),
        ({"areas": ["cpu"], "hold_s": 5}, "hold_s"),
        ({"areas": ["cpu"], "burnin_s": 30}, "burnin_s"),
        ({"areas": ["network"]}, "peer"),
        ({"areas": ["cpu"], "peer": "x;y"}, "host name"),
    ):
        with pytest.raises(HelperError) as exc:
            tester.start(req)
        assert why in exc.value.message
    job = tester.start(
        {
            "areas": ["network", "cpu"],
            "hold_s": 300,
            "burnin_s": 1800,
            "peer": "stourport",
        }
    )
    assert job["areas"] == ["cpu", "network"]  # canonical order
    assert job["expected_s"] == 2 * 315 + 1830  # burn-in warms up for 30 s, not 15
    cmd = fake.ran[-1]
    assert "--property=OOMScoreAdjust=1000" in cmd
    assert cmd[-2:] == ["--peer", "stourport"] and "cpu,network" in cmd
    fake.active.add("pimon-os.service")
    with pytest.raises(HelperError) as exc:
        tester.start({"areas": ["cpu"]})
    assert exc.value.code == "conflict"


def test_helper_ops(tmp_path: Path) -> None:
    off = Helper(
        HelperConfig.model_validate({"stress": {"enabled": False}}),
        runner=FakeSystemd(),
    )
    assert off.handle({"op": "stress_status"})["result"] == {"configured": False}
    assert off.handle({"op": "stress_stop"})["code"] == "forbidden"
    on = Helper(
        HelperConfig.model_validate({"stress": {"state_dir": str(tmp_path)}}),
        runner=FakeSystemd(),
    )
    st = on.handle({"op": "stress_status"})["result"]
    assert st["configured"] and st["rated"]["cores"] == os.cpu_count()
    assert st["rated"]["temp_limit_c"] == 85.0
    assert on.handle({"op": "stress_stop"})["code"] == "conflict"


# ---- a real (shortened) job run against stand-in tools

_FIO_WRITE = {"io_bytes": 1, "bw": 20480, "iops": 20, "clat_ns": {"mean": 1e6}}
SHIMS = {
    "stress-ng": '#!/bin/sh\necho "stress-ng $*"\nsleep 2\nexit 0\n',
    "fio": "#!/bin/sh\nsleep 1\necho '"
    + json.dumps({"jobs": [{"read": {"io_bytes": 0}, "write": _FIO_WRITE}]})
    + "'\n",
    "iperf3": "#!/bin/sh\necho '"
    + json.dumps({"end": {"sum_received": {"bits_per_second": 940e6}}})
    + "'\n",
    "vcgencmd": "#!/bin/sh\necho throttled=0x0\n",
}


@pytest.fixture
def shims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in SHIMS.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setattr(stress, "RAMP_S", 1)
    # This machine's own OOM kills must not show up as the test's.
    monkeypatch.setattr(stress, "_oom_kills", lambda: 0)
    # Don't let this machine's own temperature trip the 85 C stop mid-test.
    real = stress.Sampler.sample
    monkeypatch.setattr(
        stress.Sampler, "sample", lambda self: {**real(self), "temp_c": 50.0}
    )
    return bin_dir


def test_run_job_end_to_end_with_stand_in_tools(
    tester: StressTester, shims: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    net = {"iface": "eth0", "wireless": False, "mtu": 1500, "link_mbps": 1000,
           "achievable_mbps": 941.5}  # fmt: skip
    real_rated = stress.rated
    monkeypatch.setattr(stress, "rated", lambda: {**real_rated(), "net": net})
    rc = tester.run_job(["cpu", "storage", "network"], 2, 0, "stourport")
    st = tester.status()
    job = st["job"]
    assert job["phase"] == "done" and job["finished"]
    assert set(job["results"]) == {"cpu", "storage", "network"}, (job, st["log"])
    assert job["results"]["network"]["status"] == "pass"  # 940 = 99.8% of 941.5
    assert job["results"]["network"]["metrics"]["worst_pct"] == 99.84
    assert job["results"]["storage"]["metrics"]["seq-write"]["mb_s"] == 20.0
    assert job["summary"]["samples"] >= 2
    assert "== cpu" in st["log"] and "result:" in st["log"]
    assert rc == (0 if job["status"] == "passed" else 1)
    assert not (tester.cfg.work_dir / "pimon-stress").exists()  # cleaned up


def test_run_job_stops_on_over_temperature(
    tester: StressTester, shims: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tester.cfg.temp_limit_c = 50.0
    real = stress.Sampler.sample  # already pinned to 50 C by `shims`

    def hot(self: stress.Sampler) -> dict:
        return {**real(self), "temp_c": 85.5}

    monkeypatch.setattr(stress.Sampler, "sample", hot)
    (shims / "stress-ng").write_text("#!/bin/sh\nsleep 30\n")
    tester.run_job(["cpu"], 20, 0, None)
    job = tester.status()["job"]
    assert job["status"] == "stopped"
    assert "temperature reached 85.5 C" in job["error"]
    assert job["summary"]["peak_temp_c"] == 85.5


def test_memory_passes_the_total_to_stress_ng(
    tester: StressTester, shims: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stress-ng divides --vm-bytes between the workers, so the whole 99% target
    must go in one figure (a per-worker figure left the Pi at ~60%)."""
    gib = 1 << 30
    monkeypatch.setattr(
        stress, "_meminfo", lambda: {"MemTotal": 4 * gib, "MemAvailable": 3 * gib}
    )
    tester.run_job(["memory"], 2, 0, None)
    log = tester.status()["log"]
    want = 3 * gib - int(4 * gib * (1 - stress.MEM_SETPOINT))
    assert f"--vm-bytes {want} " in log
    assert f"{want >> 20} MiB in total" in log


def test_unreachable_peer_is_logged_and_skipped(
    tester: StressTester, shims: Path
) -> None:
    (shims / "iperf3").write_text(
        '#!/bin/sh\necho \'{"error": "unable to connect to server"}\'\nexit 1\n'
    )
    tester.run_job(["network"], 2, 2, "stourport")
    st = tester.status()
    res = st["job"]["results"]
    assert res["network"]["status"] == "skipped"
    assert res["burn-in"]["metrics"]["network"] == {}
    assert "network skipped: cannot reach iperf3 on stourport:5201" in st["log"]
    assert "unable to connect" in st["log"]


def test_memory_is_topped_up_when_the_kernel_frees_some(
    tester: StressTester, shims: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the first fill the kernel swaps others out to zram and drops cache,
    so MemAvailable rises again: the test must keep adding workers."""
    gib = 1 << 30
    reads = iter([3 * gib] + [gib // 2] * 1000)  # fill, then 0.5 GiB freed again
    monkeypatch.setattr(
        stress, "_meminfo", lambda: {"MemTotal": 4 * gib, "MemAvailable": next(reads)}
    )
    (shims / "stress-ng").write_text('#!/bin/sh\necho "stress-ng $*"\nsleep 21\n')
    tester.run_job(["memory"], 20, 0, None)
    log = tester.status()["log"]
    assert "% in use, adding" in log
    # Damped: at most 256 MiB at a time, and one top-up per 10 s to let it land
    # (the 20 s hold leaves room for two, not one every 3 s check).
    adds = [ln for ln in log.splitlines() if "$ stress-ng --vm 1 " in ln]
    assert 1 <= len(adds) <= 2, log
    assert all("--vm-bytes 268435456 " in a and "--oomable --quiet" in a for a in adds)
    job = tester.status()["job"]
    assert "memory" in job["results"], (job, log)
    assert job["results"]["memory"]["metrics"]["stress_ng_rc"] == 0


def test_memory_freed_after_the_hold_does_not_count(
    tester: StressTester, shims: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workers free their memory as they exit at the end of the hold; on
    pi-dns1 that tail (84%, then 49%) failed an area that had held 99%."""
    gib = 1 << 30
    t0 = time.monotonic()
    hold_end = 8 + stress.RAMP_S

    def meminfo() -> dict[str, int]:
        late = time.monotonic() - t0 > hold_end
        avail = 2 * gib if late else int(4 * gib * 0.005)  # 50% vs 99.5% in use
        return {"MemTotal": 4 * gib, "MemAvailable": avail}

    monkeypatch.setattr(stress, "_meminfo", meminfo)
    (shims / "stress-ng").write_text("#!/bin/sh\nsleep 13\n")  # outlives the hold
    tester.run_job(["memory"], 8, 0, None)
    res = tester.status()["job"]["results"]["memory"]
    assert res["status"] == "pass", res
    assert res["metrics"]["mean_used_pct"] == 99.5


def test_network_is_rated_on_the_port_not_a_slow_negotiated_link() -> None:
    """pi-dns1 came up at 10 Mbit/s on a misconfigured switch: 9.4 Mbit/s must
    fail against the gigabit port, and say why."""
    net = {"iface": "eth0", "wireless": False, "mtu": 1500, "link_mbps": 10,
           "max_link_mbps": 1000, "achievable_mbps": 941.5}  # fmt: skip
    res = network_result({"upload": 9.3, "download": 9.4}, net, None)
    assert res["status"] == "fail"
    assert "1000 Mbit/s port" in res["target"]
    assert "negotiated at only 10 Mbit/s" in res["achieved"]


def test_max_link_mbps_parses_ethtool(monkeypatch: pytest.MonkeyPatch) -> None:
    out = """Settings for eth0:
\tSupported ports: [ TP    MII ]
\tSupported link modes:   10baseT/Half 10baseT/Full
\t                        100baseT/Half 100baseT/Full
\t                        1000baseT/Full
\tSupported pause frame use: Symmetric Receive-only
\tAdvertised link modes:  10baseT/Half 10baseT/Full
\tSpeed: 10Mb/s
"""
    monkeypatch.setattr(stress.shutil, "which", lambda _: "/usr/sbin/ethtool")
    monkeypatch.setattr(
        stress.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, out, ""),
    )
    assert stress._max_link_mbps("eth0") == 1000


def test_memory_backs_off_when_the_kernel_kills_workers(
    tester: StressTester, shims: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the burn-in on pi-dns1 the kernel killed top-up workers (memory fell
    to 64%) and refilling straight back caused more kills: count them, aim
    lower, and wait before adding again."""
    gib = 1 << 30
    monkeypatch.setattr(
        stress,
        "_meminfo",
        lambda: {"MemTotal": 4 * gib, "MemAvailable": gib // 2},
    )
    # Top-up workers (--quiet) die after a second, as if OOM-killed.
    (shims / "stress-ng").write_text(
        '#!/bin/sh\ncase "$*" in *--quiet*) sleep 1; exit 137;; esac\nsleep 25\n'
    )
    tester.run_job(["memory"], 24, 0, None)
    st = tester.status()
    res = st["job"]["results"]["memory"]
    assert "the kernel killed 1 stress worker(s)" in st["log"]
    assert "now aiming at 99.1%" in st["log"]
    assert res["metrics"]["workers_killed"] >= 1
    assert "killed" in res["achieved"] and res["metrics"]["stress_ng_rc"] == 0
    adds = [ln for ln in st["log"].splitlines() if "$ stress-ng --vm 1 " in ln]
    assert len(adds) <= 2  # 10 s quiet after each kill, not a refill storm


def test_restarted_workers_are_seen_through_the_oom_counter(
    tester: StressTester, shims: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stress-ng restarts a worker the kernel kills, so nothing exits: in the
    pi-dns1 burn-in memory swung 99% -> 80% -> 99% while more was added. Count
    kills from /proc/vmstat, give back the newest top-up, and add nothing while
    the restarted worker is still claiming its memory."""
    gib = 1 << 30
    t0 = time.monotonic()
    kills = {"n": 0}

    def meminfo() -> dict[str, int]:
        el = time.monotonic() - t0
        if el < 8:  # settled short of the target: one top-up goes in
            used = 0.95
        elif el < 9:  # the kernel kills a worker...
            kills["n"] = 1
            used = 0.80
        else:  # ...stress-ng restarts it and it climbs back, 1% a second
            used = min(0.95, 0.80 + 0.01 * (el - 9))
        return {"MemTotal": 4 * gib, "MemAvailable": int(4 * gib * (1 - used))}

    monkeypatch.setattr(stress, "_meminfo", meminfo)
    monkeypatch.setattr(stress, "_oom_kills", lambda: kills["n"])
    (shims / "stress-ng").write_text("#!/bin/sh\nsleep 31\n")
    tester.run_job(["memory"], 30, 0, None)
    st = tester.status()
    log = st["log"]
    assert "the kernel killed 1 stress worker(s)" in log, log
    assert "gave back the last top-up" in log
    assert st["job"]["results"]["memory"]["metrics"]["workers_killed"] == 1
    # One top-up before the kill; none while the restarted worker climbs
    # (9 s to 24 s), one more only after it has levelled out.
    times = [ln[1:9] for ln in log.splitlines() if "% in use, adding" in ln]
    adds = [ln for ln in log.splitlines() if "$ stress-ng --vm 1 " in ln]
    assert len(adds) == len(times) <= 3, log
    start = datetime.strptime(log.splitlines()[0][1:9], "%H:%M:%S")
    secs = [(datetime.strptime(x, "%H:%M:%S") - start).seconds for x in times]
    assert not [x for x in secs if 10 <= x < 23], (secs, log)


def test_burn_in_yields_cpu_to_the_network_and_rates_both_directions(
    tester: StressTester, shims: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pi-dns1's burn-in: with four CPU hogs at nice 0 iperf3 managed 434 of
    941 Mbit/s, and only the upload half of --bidir was read."""
    net = {"iface": "eth0", "wireless": False, "mtu": 1500, "link_mbps": 1000,
           "achievable_mbps": 941.5}  # fmt: skip
    real_rated = stress.rated
    monkeypatch.setattr(stress, "rated", lambda: {**real_rated(), "net": net})
    monkeypatch.setattr(stress, "BURNIN_RAMP_S", 1)
    bidir = {
        "end": {
            "sum_received": {"bits_per_second": 939e6},
            "sum_received_bidir_reverse": {"bits_per_second": 600e6},
        }
    }
    (shims / "iperf3").write_text(f"#!/bin/sh\necho '{json.dumps(bidir)}'\n")
    tester.run_job(["network"], 2, 2, "stourport")
    st = tester.status()
    log = st["log"].splitlines()
    burn = log[next(i for i, ln in enumerate(log) if ln.endswith("== burn-in")) :]
    assert any("$ nice -n 19 stress-ng --cpu 0" in ln for ln in burn), burn
    assert any("$ nice -n 19 stress-ng --vm 4 " in ln for ln in burn), burn
    # Outside the burn-in nothing is niced.
    assert not any("$ nice" in ln for ln in log[: len(log) - len(burn)])
    burn_res = st["job"]["results"]["burn-in"]
    netres = burn_res["metrics"]["network"]
    assert (netres["upload"], netres["download"]) == (939.0, 600.0)
    # Rated on the both-ways rate (941.5 less the other direction's ACKs),
    # and reported, not scored: the burn-in is a stability soak.
    assert netres["achievable_mbps"] == 916.5 and netres["worst_pct"] == 65.47
    assert burn_res["areas"]["network"] == "info"


def test_burn_in_is_a_stability_soak() -> None:
    """pi-dns1's 10-minute burn-in: clock held, RAM at 99% apart from two
    refills after OOM kills, network 359/713 while RAM was held. That is a
    sound Pi; throttling or a sagging clock is not."""
    wired = {"link_mbps": 1000, "achievable_mbps": 941.5, "mtu": 1500}
    mem = [_s(mem_used_pct=99.2)] * 50 + [_s(mem_used_pct=80.0)] * 5
    res = {
        "cpu": cpu_result([_s(cpu=[99.8] * 4)], 1800),
        "memory": memory_result(mem, 0, killed=2),
        "network": network_result(
            {"upload": 359.4, "download": 712.6}, wired, None, both_ways=True
        ),
    }
    assert res["memory"]["status"] == "fail"  # mean 97.45%: fine solo, not here
    ok = burnin_result(res)
    assert ok["status"] == "pass", ok
    assert ok["areas"] == {"cpu": "pass", "memory": "pass", "network": "info"}
    assert "held at 99.2% median" in ok["achieved"]
    assert "measured, not scored" in ok["achieved"]
    throttled = burnin_result(res, throttled=0x4)
    assert throttled["status"] == "fail" and "throttling" in throttled["achieved"]
    low = {**res, "memory": memory_result([_s(mem_used_pct=97.0)] * 5, 0)}
    assert burnin_result(low)["status"] == "fail"
    bad = {**res, "memory": memory_result(mem, 2)}
    assert "verification errors" in burnin_result(bad)["achieved"]
