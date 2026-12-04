"""Static hardware/OS identity: board revision, serial, OS release, SD card."""

from __future__ import annotations

import platform
import socket
from pathlib import Path

import psutil

from pimon.agent.vcgencmd import VcGenCmd

# Board revision code fields, from
# https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#new-style-revision-codes
_BOARD_TYPES: dict[int, str] = {
    0x00: "A",
    0x01: "B",
    0x02: "A+",
    0x03: "B+",
    0x04: "2B",
    0x06: "CM1",
    0x08: "3B",
    0x09: "Zero",
    0x0A: "CM3",
    0x0C: "Zero W",
    0x0D: "3B+",
    0x0E: "3A+",
    0x10: "CM3+",
    0x11: "4B",
    0x12: "Zero 2 W",
    0x13: "400",
    0x14: "CM4",
    0x15: "CM4S",
    0x17: "5",
}
_PROCESSORS: dict[int, str] = {
    0: "BCM2835",
    1: "BCM2836",
    2: "BCM2837",
    3: "BCM2711",
    4: "BCM2712",
}
_MANUFACTURERS: dict[int, str] = {
    0: "Sony UK",
    1: "Egoman",
    2: "Embest",
    3: "Sony Japan",
    4: "Embest",
    5: "Stadium",
}
_MEMORY_MB: dict[int, int] = {
    0: 256,
    1: 512,
    2: 1024,
    3: 2048,
    4: 4096,
    5: 8192,
    6: 16384,
}


def read_text(path: str | Path) -> str | None:
    """Read a sysfs/procfs file; device-tree strings carry a trailing NUL."""
    try:
        return Path(path).read_text(errors="replace").strip().strip("\x00")
    except OSError:
        return None


def decode_revision(code: str | None) -> dict[str, object] | None:
    """Decode a new-style revision code (e.g. ``c03114`` = 4B 1.4, 4GB, Sony UK)."""
    if not code:
        return None
    try:
        value = int(code, 16)
    except ValueError:
        return None
    if not value & (1 << 23):
        return {"code": code, "new_style": False}
    board_type = (value >> 4) & 0xFF
    return {
        "code": code,
        "new_style": True,
        "board": _BOARD_TYPES.get(board_type, f"unknown (0x{board_type:02x})"),
        "pcb_revision": f"1.{value & 0xF}",
        "processor": _PROCESSORS.get((value >> 12) & 0xF, "unknown"),
        "manufacturer": _MANUFACTURERS.get((value >> 16) & 0xF, "unknown"),
        "memory_mb": _MEMORY_MB.get((value >> 20) & 0x7),
        "overvoltage_disallowed": bool(value & (1 << 31)),
        "otp_program_disallowed": bool(value & (1 << 30)),
        "otp_read_disallowed": bool(value & (1 << 29)),
        "warranty_voided": bool(value & (1 << 25)),
    }


def parse_cpuinfo(text: str | None) -> dict[str, str]:
    """Return the board-level fields (the ones after the per-core blocks)."""
    fields: dict[str, str] = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() in {"Hardware", "Revision", "Serial", "Model"}:
            fields[key.strip().lower()] = value.strip()
    return fields


def parse_os_release(text: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value.strip().strip('"')
    return out


def sd_card_info() -> dict[str, str | None] | None:
    """Identity of the boot SD card / eMMC, if one is present."""
    base = Path("/sys/block/mmcblk0/device")
    if not base.exists():
        return None
    return {
        name: read_text(base / name)
        for name in ("type", "name", "manfid", "oemid", "date", "serial", "cid")
    }


def collect_static_info(vc: VcGenCmd) -> dict[str, object]:
    cpuinfo = parse_cpuinfo(read_text("/proc/cpuinfo"))
    os_release = parse_os_release(read_text("/etc/os-release"))
    uname = platform.uname()
    return {
        "hostname": socket.gethostname(),
        "model": read_text("/proc/device-tree/model") or cpuinfo.get("model"),
        "serial": read_text("/sys/firmware/devicetree/base/serial-number")
        or cpuinfo.get("serial"),
        "revision": decode_revision(cpuinfo.get("revision")),
        "is_raspberry_pi": "raspberry pi"
        in (read_text("/proc/device-tree/model") or "").lower(),
        "os": {
            "pretty_name": os_release.get("PRETTY_NAME"),
            "id": os_release.get("ID"),
            "version_id": os_release.get("VERSION_ID"),
            "codename": os_release.get("VERSION_CODENAME"),
        },
        "kernel": {"release": uname.release, "version": uname.version},
        "architecture": uname.machine,
        "python": platform.python_version(),
        "cpu_count": psutil.cpu_count(logical=True),
        "memory_total": psutil.virtual_memory().total,
        "boot_time": psutil.boot_time(),
        "firmware": vc.firmware_version(),
        "bootloader": vc.bootloader_version(),
        "mem_split_mb": vc.mem_split_mb() if vc.available else None,
        "sd_card": sd_card_info(),
        "vcgencmd_available": vc.available,
    }
