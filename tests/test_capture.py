from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from pimon.helper.capture import UNIT, CaptureController
from pimon.helper.config import CaptureConfig
from pimon.helper.protocol import HelperError

RID = "00c0cab12345"


class FakeWifi:
    def __init__(self) -> None:
        self.claimed: list[str] = []
        self.released: list[str] = []
        self.monitor = True

    def inventory(self) -> list[dict[str, Any]]:
        allowed = [["monitor"], ["client"]] if self.monitor else [["client"]]
        channels = [
            {"channel": 1, "band": "2.4", "disabled": False},
            {"channel": 6, "band": "2.4", "disabled": False},
            {"channel": 36, "band": "5", "disabled": False},
            {"channel": 149, "band": "5", "disabled": True},
        ]
        return [{"id": RID, "primary": "wlan0", "mac": "00:c0:ca:b1:23:45",
                 "phy": "phy0", "allowed": allowed, "channels": channels}]  # fmt: skip

    def claim_for_capture(self, rid: str) -> dict[str, Any]:
        self.claimed.append(rid)
        return {"phy": "phy0", "interface": "wlan0", "mac": "00:c0:ca:b1:23:45"}

    def release_capture(self, rid: str) -> list[str]:
        self.released.append(rid)
        return ["client reconnected"]


class FakeSystemd:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.active = False
        self.monitor_rc = 0

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        out, rc = "", 0
        if cmd[:2] == ["systemctl", "is-active"]:
            out, rc = ("active\n", 0) if self.active else ("inactive\n", 3)
        elif cmd[0] == "systemd-run":
            self.active = True
        elif cmd[:2] == ["systemctl", "stop"]:
            self.active = False
        elif cmd[:3] == ["iw", "dev", "wlan0"] and "monitor" in cmd:
            rc = self.monitor_rc
            if rc:
                out = "nl80211 not found"
        elif cmd[0] == "journalctl":
            out = "tcpdump: wlan0: That device is not up\n"
        return subprocess.CompletedProcess(cmd, rc, out, "")


@pytest.fixture
def ctl(tmp_path: Path) -> tuple[CaptureController, FakeWifi, FakeSystemd]:
    cfg = CaptureConfig(
        state_dir=tmp_path / "state", out_dir=tmp_path / "files", keep=3
    )
    fake = FakeSystemd()
    wifi = FakeWifi()
    present = {"tcpdump": "/usr/bin/tcpdump"}
    c = CaptureController(
        cfg, fake, config_path=tmp_path / "helper.yaml", wifi=wifi,
        which=lambda n: present.get(n),
    )  # fmt: skip
    c._sleep = lambda _d: None
    return c, wifi, fake


def test_status_lists_tools_and_files(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    st = c.status()
    assert st["configured"] and st["can_capture"] and st["running"] is False
    assert st["tools"] == {"tcpdump": True, "tshark": False}
    assert st["files"] == [] and st["capture"] is None
    c.cfg.out_dir.mkdir(parents=True)
    (c.cfg.out_dir / "cap-wlan0-ch6-x.pcap").write_bytes(b"\xd4\xc3\xb2\xa1")
    assert c.status()["files"][0]["name"] == "cap-wlan0-ch6-x.pcap"


def test_start_claims_sets_monitor_and_launches(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, wifi, fake = ctl
    st = c.start({"tool": "tcpdump", "radio": RID, "channel": 6})
    assert wifi.claimed == [RID]
    assert ["iw", "dev", "wlan0", "set", "type", "monitor"] in fake.calls
    assert ["iw", "dev", "wlan0", "set", "channel", "6"] in fake.calls
    launch = next(x for x in fake.calls if x and x[0] == "systemd-run")
    assert f"--unit={UNIT}" in launch
    assert "/usr/bin/tcpdump" in launch and "-w" in launch
    assert st["running"] and st["capture"]["channel"] == 6
    assert c.claimed_radio() == RID


def test_start_hop_launches_hopper(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    from pimon.helper.capture import HOP_UNIT

    c, _wifi, fake = ctl
    st = c.start({"tool": "tcpdump", "radio": RID, "hop": True, "band": "2.4"})
    # A second transient unit runs the hopper over the 2.4 GHz channels only.
    hop = next(x for x in fake.calls if x and x[0] == "systemd-run"
               and f"--unit={HOP_UNIT}" in x)  # fmt: skip
    loop = hop[-1]
    assert "iw dev wlan0 set channel" in loop
    assert "for ch in 1 6;" in loop  # 2.4 GHz channels, 5 GHz excluded
    assert st["capture"]["hop"] and st["capture"]["band"] == "2.4"
    assert st["capture"]["hop_channels"] == [1, 6]
    assert "hop" in st["capture"]["file"]


def test_stop_also_stops_hopper(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    from pimon.helper.capture import HOP_UNIT

    c, _wifi, fake = ctl
    c.start({"tool": "tcpdump", "radio": RID, "hop": True, "band": "all"})
    c.stop()
    assert ["systemctl", "stop", HOP_UNIT] in fake.calls


def test_start_hop_rejects_empty_band(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, wifi, _fake = ctl
    wifi.monitor = True
    # No 6 GHz channels in the fake inventory.
    resp_err = None
    try:
        c.start({"tool": "tcpdump", "radio": RID, "hop": True, "band": "6"})
    except HelperError as e:
        resp_err = e
    assert resp_err is not None and resp_err.code == "invalid"


def test_start_refused_when_kismet_busy(tmp_path: Path) -> None:
    cfg = CaptureConfig(state_dir=tmp_path / "s", out_dir=tmp_path / "f")
    fake = FakeSystemd()
    wifi = FakeWifi()
    c = CaptureController(
        cfg, fake, wifi=wifi, which=lambda n: "/usr/bin/tcpdump",
        kismet_busy=lambda: RID,
    )  # fmt: skip
    c._sleep = lambda _d: None
    with pytest.raises(HelperError) as e:
        c.start({"tool": "tcpdump", "radio": RID, "channel": 6})
    assert e.value.code == "conflict" and "Kismet" in e.value.message
    assert wifi.claimed == []  # never touched the adapter


def test_kismet_refuses_when_a_capture_holds_the_radio(tmp_path: Path) -> None:
    """The reverse guard: Kismet will not start while a capture is claimed."""
    from pimon.helper.config import KismetConfig
    from pimon.helper.kismet import KismetController

    kcfg = KismetConfig(
        config_file=tmp_path / "k.conf", log_dir=tmp_path / "kl",
        state_dir=tmp_path / "ks",
    )  # fmt: skip

    def krun(cmd, timeout):
        if cmd[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(cmd, 3, "inactive\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    k = KismetController(kcfg, krun, wifi=FakeWifi(), which=lambda n: "/usr/bin/kismet")
    k.capture_busy = lambda: RID  # a capture holds the adapter
    with pytest.raises(HelperError) as e:
        k.start({"radio": RID, "mode": "hop"})
    assert e.value.code == "conflict" and "capture" in e.value.message


def test_start_refuses_non_monitor_radio(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, wifi, _fake = ctl
    wifi.monitor = False
    with pytest.raises(HelperError) as e:
        c.start({"tool": "tcpdump", "radio": RID, "channel": 6})
    assert e.value.code == "invalid"
    assert wifi.claimed == []


def test_start_releases_and_reports_when_monitor_fails(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, wifi, fake = ctl
    fake.monitor_rc = 1
    with pytest.raises(HelperError) as e:
        c.start({"tool": "tcpdump", "radio": RID, "channel": 6})
    assert e.value.code == "failed"
    assert wifi.released == [RID]
    assert not c.claim_file.exists()


def test_start_requires_installed_tool(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    with pytest.raises(HelperError) as e:
        c.start({"tool": "tshark", "radio": RID, "channel": 6})
    assert e.value.code == "failed" and "tshark" in e.value.message


def test_capture_file_extension_matches_format(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    c._which = lambda n: f"/usr/bin/{n}"  # both tools present
    c.start({"tool": "tshark", "radio": RID, "channel": 6})
    assert c._read_claim()["file"].endswith(".pcapng")  # tshark → pcapng
    c.stop()
    c.start({"tool": "tcpdump", "radio": RID, "channel": 6})
    assert c._read_claim()["file"].endswith(".pcap")  # tcpdump → pcap


def test_stop_releases_and_makes_file_readable(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, wifi, fake = ctl
    c.start({"tool": "tcpdump", "radio": RID, "channel": 6})
    fname = c._read_claim()["file"]
    c.cfg.out_dir.mkdir(parents=True, exist_ok=True)
    (c.cfg.out_dir / fname).write_bytes(b"\xd4\xc3\xb2\xa1")
    out = c.stop()
    assert out["stopped"] and out["file"] == fname
    assert wifi.released == [RID]
    assert c.claimed_radio() is None
    assert (c.cfg.out_dir / fname).stat().st_mode & 0o044


def test_stop_when_process_already_ended_still_releases(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, wifi, fake = ctl
    c.start({"tool": "tcpdump", "radio": RID, "channel": 6})
    fake.active = False  # the capture self-terminated (RuntimeMaxSec)
    assert c.status()["process_ended"] is True
    assert c.claimed_radio() == RID  # still reserved until stopped
    c.stop()
    assert wifi.released == [RID] and c.claimed_radio() is None


def test_delete_validates_and_removes(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    c.cfg.out_dir.mkdir(parents=True)
    (c.cfg.out_dir / "cap-a.pcap").write_bytes(b"x")
    assert c.delete("cap-a.pcap") == {"deleted": "cap-a.pcap"}
    with pytest.raises(HelperError):
        c.delete("../etc/passwd")
    with pytest.raises(HelperError):
        c.delete("missing.pcap")


def test_prune_keeps_only_configured_number(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    c.cfg.out_dir.mkdir(parents=True)
    import os
    import time

    for i in range(6):
        p = c.cfg.out_dir / f"cap-{i}.pcap"
        p.write_bytes(b"x")
        os.utime(p, (time.time() + i, time.time() + i))
    c._prune()  # keep=3
    left = sorted(p.name for p in c.cfg.out_dir.glob("*.pcap"))
    assert left == ["cap-3.pcap", "cap-4.pcap", "cap-5.pcap"]


def test_file_path_rejects_traversal(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    with pytest.raises(HelperError):
        c.file_path("../../etc/passwd")


def test_analyze_extracts_hashes(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd], tmp_path: Path
) -> None:
    c, _wifi, _fake = ctl
    c.cfg.out_dir.mkdir(parents=True)
    src = c.cfg.out_dir / "cap-wlan0-ch6-x.pcap"
    src.write_bytes(b"\xd4\xc3\xb2\xa1rest")
    calls: list[list[str]] = []

    def run(cmd, timeout):
        calls.append(list(cmd))
        if cmd and cmd[0].endswith("hcxpcapngtool"):
            # Write the output file it was asked to produce.
            out = Path(cmd[cmd.index("-o") + 1])
            out.write_text("WPA*02*...\n")
            return subprocess.CompletedProcess(cmd, 0, "PMKID(s)...: 1\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    c._run = run
    c._which = lambda n: "/usr/bin/hcxpcapngtool" if n == "hcxpcapngtool" else None
    out = c.analyze("cap-wlan0-ch6-x.pcap")
    assert out["found"] and out["produced"] == "cap-wlan0-ch6-x.hc22000"
    assert (c.cfg.out_dir / "cap-wlan0-ch6-x.hc22000").exists()
    assert [
        f["kind"] for f in c.status()["files"] if f["name"].endswith(".hc22000")
    ] == ["hashes"]


def test_analyze_reports_when_nothing_found(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    c.cfg.out_dir.mkdir(parents=True)
    (c.cfg.out_dir / "empty.pcap").write_bytes(b"\xd4\xc3\xb2\xa1")
    # hcxpcapngtool writes an empty output when there's nothing to extract.
    c._run = lambda cmd, timeout: subprocess.CompletedProcess(cmd, 0, "0 PMKID\n", "")
    c._which = lambda n: "/usr/bin/hcxpcapngtool" if n == "hcxpcapngtool" else None
    out = c.analyze("empty.pcap")
    assert out["found"] is False and out["produced"] is None
    assert not (c.cfg.out_dir / "empty.hc22000").exists()


def test_analyze_needs_hcxtools(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    c.cfg.out_dir.mkdir(parents=True)
    (c.cfg.out_dir / "a.pcap").write_bytes(b"x")
    with pytest.raises(HelperError) as e:
        c.analyze("a.pcap")
    assert e.value.code == "failed" and "hcxtools" in e.value.message


def test_analyze_rejects_non_capture_and_download_allows_hashes(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    with pytest.raises(HelperError):
        c.analyze("something.hc22000")  # not a raw capture
    c.cfg.out_dir.mkdir(parents=True)
    (c.cfg.out_dir / "x.hc22000").write_text("WPA*02")
    assert c.file_path("x.hc22000").name == "x.hc22000"


def _inspect_ctl(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd], run
) -> CaptureController:
    c, _wifi, _fake = ctl
    c.cfg.out_dir.mkdir(parents=True)
    (c.cfg.out_dir / "cap.pcap").write_bytes(b"\xd4\xc3\xb2\xa1")
    c._run = run
    c._which = lambda n: "/usr/bin/tshark" if n == "tshark" else None
    return c


def test_status_reports_inspect_capability(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    assert c.status()["can_inspect"] is False
    c._which = lambda n: "/usr/bin/tshark" if n == "tshark" else None
    assert c.status()["can_inspect"] is True


def test_inspect_list_pages_and_parses(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    lines = "\n".join(
        f"{n}\t0.00{n}\t10.0.0.{n}\t10.0.0.9\tTCP\t66\tinfo {n}" for n in range(1, 6)
    )

    def run(cmd, timeout):
        assert "-T" in cmd and "fields" in cmd
        return subprocess.CompletedProcess(cmd, 0, lines + "\n", "")

    c = _inspect_ctl(ctl, run)
    out = c.inspect({"name": "cap.pcap", "offset": 2, "limit": 2})
    assert out["mode"] == "list" and out["total"] == 5 and out["truncated"] is False
    assert [p["no"] for p in out["packets"]] == [2, 3]
    assert out["packets"][0]["proto"] == "TCP" and out["packets"][0]["info"] == "info 2"
    assert out["packets"][0]["len"] == 66


def test_inspect_detail_runs_V_and_x(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    def run(cmd, timeout):
        assert "-V" in cmd and "-x" in cmd and "frame.number==3" in cmd
        return subprocess.CompletedProcess(cmd, 0, "Frame 3: ...\n0000  00 11\n", "")

    c = _inspect_ctl(ctl, run)
    out = c.inspect({"name": "cap.pcap", "packet": 3})
    assert out["mode"] == "detail" and out["packet"] == 3
    assert "Frame 3" in out["text"]


def test_inspect_detail_missing_packet_is_not_found(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c = _inspect_ctl(ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, "", ""))
    with pytest.raises(HelperError) as e:
        c.inspect({"name": "cap.pcap", "packet": 99})
    assert e.value.code == "not_found"


def test_inspect_passes_and_rejects_filters(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    seen: list[list[str]] = []

    def run(cmd, timeout):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    c = _inspect_ctl(ctl, run)
    c.inspect({"name": "cap.pcap", "filter": "eapol || arp"})
    assert "-Y" in seen[0] and "eapol || arp" in seen[0]
    with pytest.raises(HelperError) as e:
        c.inspect({"name": "cap.pcap", "filter": "foo; rm -rf /"})
    assert e.value.code == "invalid"


def test_inspect_needs_tshark(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    c.cfg.out_dir.mkdir(parents=True)
    (c.cfg.out_dir / "cap.pcap").write_bytes(b"x")
    with pytest.raises(HelperError) as e:
        c.inspect({"name": "cap.pcap"})
    assert e.value.code == "failed" and "tshark" in e.value.message


def test_inspect_rejects_hashes_file(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    c._which = lambda n: "/usr/bin/tshark" if n == "tshark" else None
    with pytest.raises(HelperError):
        c.inspect({"name": "cap.hc22000"})


_AP = "aa:bb:cc:00:00:01"
_CLIENT = "11:22:33:44:55:66"
_BCAST = "ff:ff:ff:ff:ff:ff"


def _graph_lines() -> str:
    rows = [
        ("0x0008", _AP, _BCAST, _AP, "Home", "-40"),  # beacon
        ("0x0004", _CLIENT, _BCAST, _BCAST, "Home", "-55"),  # probe request
        ("0x0000", _CLIENT, _AP, _AP, "", "-53"),  # assoc request
        ("0x0020", _CLIENT, _AP, _AP, "", "-50"),  # data
        ("0x000c", _AP, _CLIENT, _AP, "", "-45"),  # deauth
    ]
    return "\n".join("\t".join(r) for r in rows) + "\n"


def test_graph_builds_nodes_edges_and_gps_seam(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c = _inspect_ctl(
        ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, _graph_lines(), "")
    )
    g = c.graph("cap.pcap")
    nodes = {n["id"]: n for n in g["nodes"]}
    assert nodes[_AP]["type"] == "ap" and nodes[_AP]["label"] == "Home"
    assert nodes[_CLIENT]["type"] == "client"
    assert (
        nodes["ssid:Home"]["type"] == "ssid" and nodes["ssid:Home"]["label"] == "Home"
    )
    assert nodes[_AP]["rssi"] == -40 and nodes[_CLIENT]["rssi"] == -45
    kinds = {(e["src"], e["dst"], e["kind"]) for e in g["edges"]}
    assert (_CLIENT, "ssid:Home", "probe") in kinds
    assert (_CLIENT, _AP, "attempt") in kinds
    assert (_CLIENT, _AP, "connected") in kinds
    assert (_AP, _CLIENT, "deauth") in kinds
    assert g["counts"] == {"ap": 1, "client": 1, "ssid": 1}
    assert g["gps"] == {"available": False, "source": None}
    assert g["truncated"] is False


def test_graph_skips_broadcast_edges(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    line = "\t".join(("0x0020", _CLIENT, _BCAST, _AP, "", "-50")) + "\n"
    c = _inspect_ctl(ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, line, ""))
    g = c.graph("cap.pcap")
    assert all(e["dst"] != _BCAST for e in g["edges"])


def test_graph_needs_tshark_and_a_real_capture(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    c.cfg.out_dir.mkdir(parents=True)
    (c.cfg.out_dir / "cap.pcap").write_bytes(b"x")
    with pytest.raises(HelperError) as e:
        c.graph("cap.pcap")
    assert "tshark" in e.value.message
    c._which = lambda n: "/usr/bin/tshark" if n == "tshark" else None
    with pytest.raises(HelperError):
        c.graph("cap.hc22000")


def test_status_reports_map_capability(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    assert c.status()["can_map"] is False
    c._which = lambda n: "/usr/bin/tshark" if n == "tshark" else None
    assert c.status()["can_map"] is True


def test_graph_injects_us_marker_for_our_silent_radio(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    # Our monitor adapter is silent, so it isn't a device in the capture; the
    # map still gets an "Us" marker from the Wi-Fi inventory.
    c = _inspect_ctl(
        ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, _graph_lines(), "")
    )
    g = c.graph("cap.pcap")
    us = [n for n in g["nodes"] if n["type"] == "self"]
    assert len(us) == 1 and us[0]["label"] == "Us"
    assert us[0]["id"] == "00:c0:ca:b1:23:45"


def test_graph_relabels_our_radio_when_it_appears(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    our = "00:c0:ca:b1:23:45"
    line = "\t".join(("0x0020", our, _AP, _AP, "", "-50")) + "\n"
    c = _inspect_ctl(ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, line, ""))
    g = c.graph("cap.pcap")
    ours = [n for n in g["nodes"] if n["id"] == our]
    assert len(ours) == 1 and ours[0]["type"] == "self" and ours[0]["label"] == "Us"


def _dev_line(
    ts,
    sa,
    *,
    sar="",
    bssid="",
    ssid="",
    wps=("", "", "", "", ""),
    tags="",
    ext="",
    akms="",
    rsnver="",
    host="",
    vclass="",
    nbios="",
    dresp="",
    dptr="",
    dsrv="",
    uagent="",
    server="",
):
    return "\t".join(
        (
            ts,
            sa,
            sar,
            bssid,
            ssid,
            *wps,
            tags,
            ext,
            akms,
            rsnver,
            host,
            vclass,
            nbios,
            dresp,
            dptr,
            dsrv,
            uagent,
            server,
        )
    )


def test_devices_fingerprints_ap_and_client(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    ap = "a0:b1:c2:00:00:01"  # a0 → not locally-administered
    client = "de:ad:be:ef:00:02"  # de → 0xde & 0x02 → randomised
    lines = (
        "\n".join(
            [
                # AP beacon: SSID Home, WPA3 (akm 8), VHT (tag 191), WPS model present
                _dev_line(
                    "0x0008",
                    ap,
                    sar="Cisco_00:00:01",
                    bssid=ap,
                    ssid="Home",
                    wps=("GW", "Cisco", "RV340", "v2", "SN1"),
                    tags="45,191",
                    akms="8",
                    rsnver="1",
                ),
                # client probe for Cafe, HE (ext 35)
                _dev_line("0x0004", client, ssid="Cafe", ext="35"),
            ]
        )
        + "\n"
    )
    c = _inspect_ctl(ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, lines, ""))
    d = c.devices("cap.pcap")
    bymac = {x["mac"]: x for x in d["devices"]}
    a = bymac[ap]
    assert a["role"] == "ap" and a["vendor"] == "Cisco" and a["random"] is False
    assert a["advertised"] == ["Home"] and a["security"] == "WPA3"
    assert a["wifi_gen"] == "Wi-Fi 5" and a["wps"]["model_name"] == "RV340"
    assert a["wps_enabled"] is True
    cl = bymac[client]
    assert cl["role"] == "client" and cl["random"] is True
    assert cl["probed"] == ["Cafe"] and cl["wifi_gen"] == "Wi-Fi 6"
    assert d["open_net_data"] is False


def test_devices_reads_open_network_hostnames(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    sta = "11:22:33:44:55:66"
    line = (
        _dev_line(
            "0x0020",
            sta,
            host="scotts-laptop",
            vclass="MSFT 5.0",
            nbios="SCOTTS-PC",
            dresp="Scotts-Apple-TV.local,x._airplay._tcp.local",
            uagent="iPhone14,2 iOS/17",
            server="Linux/5 UPnP/1.0 MiniDLNA/1.3",
        )
        + "\n"
    )
    c = _inspect_ctl(ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, line, ""))
    d = c.devices("cap.pcap")
    sta_d = d["devices"][0]
    assert sta_d["hostname"] == "scotts-laptop" and sta_d["netbios"] == "SCOTTS-PC"
    assert sta_d["vendor_class"] == "MSFT 5.0" and d["open_net_data"] is True
    assert "Scotts-Apple-TV.local" in sta_d["mdns"]
    assert sta_d["user_agent"].startswith("iPhone14") and "UPnP" in sta_d["ssdp"]


def test_devices_marks_us(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    our = "00:c0:ca:b1:23:45"
    line = _dev_line("0x0004", our, ssid="X") + "\n"
    c = _inspect_ctl(ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, line, ""))
    d = c.devices("cap.pcap")
    assert d["devices"][0]["self"] is True


def test_devices_needs_tshark(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _w, _f = ctl
    c.cfg.out_dir.mkdir(parents=True, exist_ok=True)
    (c.cfg.out_dir / "cap.pcap").write_bytes(b"x")
    with pytest.raises(HelperError) as e:
        c.devices("cap.pcap")
    assert "tshark" in e.value.message


def test_keys_add_stores_pmk_not_passphrase(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    import json as _json

    c, _w, _f = ctl
    out = c.keys_add("MyNet", "sekretpass")
    assert out == {"keys": [{"ssid": "MyNet"}]}  # no key material returned
    stored = _json.loads((c.cfg.state_dir / "wpa_keys.json").read_text())
    assert stored[0]["ssid"] == "MyNet"
    assert len(stored[0]["pmk"]) == 64 and "sekretpass" not in str(stored)
    assert (c.cfg.state_dir / "wpa_keys.json").stat().st_mode & 0o777 == 0o600


def test_keys_add_validates_and_dedupes(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _w, _f = ctl
    with pytest.raises(HelperError):
        c.keys_add("MyNet", "short")  # < 8 chars
    c.keys_add("MyNet", "firstpass")
    c.keys_add("MyNet", "secondpass")  # same SSID replaces
    assert c.keys_list() == {"keys": [{"ssid": "MyNet"}]}
    c.keys_remove("MyNet")
    assert c.keys_list() == {"keys": []}


def test_owned_add_list_remove(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _w, _f = ctl
    c.owned_add("mac", "AA:BB:CC:DD:EE:FF", "My doorbell")
    c.owned_add("ssid", "Home", "")
    owned = c.owned_list()["owned"]
    # MAC normalised to lower-case; label kept; ssid stored verbatim.
    assert {
        "kind": "mac",
        "value": "aa:bb:cc:dd:ee:ff",
        "label": "My doorbell",
    } in owned
    assert {"kind": "ssid", "value": "Home", "label": ""} in owned
    assert (c.cfg.state_dir / "owned.json").stat().st_mode & 0o777 == 0o600
    # Re-adding the same MAC (any case) replaces rather than duplicates.
    c.owned_add("mac", "aa:bb:cc:dd:ee:ff", "Front door")
    macs = [o for o in c.owned_list()["owned"] if o["kind"] == "mac"]
    assert macs == [
        {"kind": "mac", "value": "aa:bb:cc:dd:ee:ff", "label": "Front door"}
    ]
    c.owned_remove("mac", "AA:BB:CC:DD:EE:FF")
    assert [o["kind"] for o in c.owned_list()["owned"]] == ["ssid"]


def test_owned_add_validates(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _w, _f = ctl
    with pytest.raises(HelperError):
        c.owned_add("mac", "not-a-mac", "")
    with pytest.raises(HelperError):
        c.owned_add("other", "x", "")
    with pytest.raises(HelperError):
        c.owned_add("ssid", "", "")


def test_decrypt_opts_applied_to_tshark(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _w, _f = ctl
    assert c._decrypt_opts() == []  # none stored → no decryption
    c.keys_add("MyNet", "sekretpass")
    opts = c._decrypt_opts()
    assert "wlan.enable_decryption:TRUE" in opts
    assert any(o.startswith('uat:80211_keys:"wpa-psk"') for o in opts)
    seen: list[list[str]] = []

    def run(cmd, t):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    c2 = _inspect_ctl(ctl, run)  # same controller, now with tshark + the key
    c2.devices("cap.pcap")
    assert "wlan.enable_decryption:TRUE" in seen[-1]


def test_devices_decodes_hex_ssid_and_classifies(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    ap = "f0:45:da:00:00:01"  # f0 → not locally-administered
    ring_hex = b"Ring Setup fc".hex()  # tshark emits wlan.ssid as hex bytes
    assert ring_hex == "52696e67205365747570206663"
    line = _dev_line("0x0008", ap, bssid=ap, ssid=ring_hex) + "\n"
    c = _inspect_ctl(ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, line, ""))
    dev = c.devices("cap.pcap")["devices"][0]
    assert dev["advertised"] == ["Ring Setup fc"]  # decoded, not raw hex
    assert "Ring" in dev["kind"] and "setup" in dev["kind"].lower()


def test_decode_ssid_keeps_text_and_binary() -> None:
    from pimon.helper.capture import _decode_ssid

    assert _decode_ssid("Home") == "Home"  # plain text, left alone
    assert _decode_ssid("") == ""
    # A hex-looking but non-printable SSID is kept as-is (bytes de ad be ef).
    assert _decode_ssid("deadbeef") == "deadbeef"
    assert _decode_ssid("48656c6c6f") == "Hello"  # printable → decoded


def _auth_line(no, trel, sub, sa, da, bssid, ssid="", chan="", info=""):
    return "\t".join((no, trel, sub, sa, da, bssid, ssid, chan, info))


def test_auth_lists_join_sequence_and_eapol(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    sta, ap = "11:22:33:44:55:66", "f0:45:da:f0:d7:fd"
    lines = (
        "\n".join(
            [
                # authentication, assoc request, then the 4-way handshake (M1..M4)
                _auth_line("10", "1.0", "0x000b", sta, ap, ap, chan="6"),
                _auth_line("11", "1.1", "0x0000", sta, ap, ap, ssid="Home", chan="6"),
                _auth_line(
                    "20",
                    "2.0",
                    "0x0028",
                    ap,
                    sta,
                    ap,
                    chan="6",
                    info="EAPOL Key (Message 1 of 4)",
                ),
                _auth_line(
                    "21",
                    "2.1",
                    "0x0028",
                    sta,
                    ap,
                    ap,
                    chan="6",
                    info="EAPOL Key (Message 2 of 4)",
                ),
                _auth_line(
                    "22",
                    "2.2",
                    "0x0028",
                    ap,
                    sta,
                    ap,
                    chan="6",
                    info="EAPOL Key (Message 3 of 4)",
                ),
                _auth_line(
                    "23",
                    "2.3",
                    "0x0028",
                    sta,
                    ap,
                    ap,
                    chan="6",
                    info="EAPOL Key (Message 4 of 4)",
                ),
                _auth_line("30", "3.0", "0x000c", ap, sta, ap, chan="6"),  # deauth
            ]
        )
        + "\n"
    )
    c = _inspect_ctl(ctl, lambda cmd, t: subprocess.CompletedProcess(cmd, 0, lines, ""))
    d = c.auth("cap.pcap")
    kinds = [e["kind"] for e in d["events"]]
    assert kinds == [
        "Authentication",
        "Assoc request",
        "EAPOL M1",
        "EAPOL M2",
        "EAPOL M3",
        "EAPOL M4",
        "Deauth",
    ]
    first = d["events"][0]
    assert first["sta"] == sta and first["ap"] == ap and first["channel"] == 6
    assert d["events"][1]["ssid"] == "Home"


def test_auth_needs_tshark(
    ctl: tuple[CaptureController, FakeWifi, FakeSystemd],
) -> None:
    c, _wifi, _fake = ctl
    c.cfg.out_dir.mkdir(parents=True)
    (c.cfg.out_dir / "cap.pcap").write_bytes(b"x")
    c._which = lambda _n: None
    with pytest.raises(HelperError) as e:
        c.auth("cap.pcap")
    assert e.value.code == "failed" and "tshark" in e.value.message
