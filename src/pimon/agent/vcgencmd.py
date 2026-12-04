"""Wrapper and parsers for the VideoCore ``vcgencmd`` tool.

``vcgencmd`` is the only source for several Pi-specific readings (throttle state,
rail voltages, per-block clocks, firmware version). It needs access to
``/dev/vchiq``, which on Raspberry Pi OS means membership of the ``video`` group.
Every method returns ``None`` rather than raising when the tool or a reading is
unavailable, so the agent still works on non-Pi hosts and on firmware that drops
a command.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess

log = logging.getLogger(__name__)

CLOCKS: tuple[str, ...] = (
    "arm",
    "core",
    "h264",
    "isp",
    "v3d",
    "uart",
    "pwm",
    "emmc",
    "pixel",
    "vec",
    "hdmi",
    "dpi",
)
VOLTAGE_RAILS: tuple[str, ...] = ("core", "sdram_c", "sdram_i", "sdram_p")

# Bit positions documented at
# https://www.raspberrypi.com/documentation/computers/os.html#get_throttled
THROTTLE_BITS: dict[int, str] = {
    0: "under_voltage",
    1: "arm_freq_capped",
    2: "throttled",
    3: "soft_temp_limit",
    16: "under_voltage_occurred",
    17: "arm_freq_capped_occurred",
    18: "throttled_occurred",
    19: "soft_temp_limit_occurred",
}

_KV_RE = re.compile(r"^[\w()]+=(?P<value>.+)$")
_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")


def _value(output: str | None) -> str | None:
    """Return the right-hand side of a ``key=value`` vcgencmd reply."""
    if not output:
        return None
    match = _KV_RE.match(output.strip())
    return match.group("value") if match else None


def parse_temp(output: str | None) -> float | None:
    """``temp=48.2'C`` -> 48.2"""
    value = _value(output)
    match = _NUMBER_RE.search(value) if value else None
    return float(match.group()) if match else None


def parse_volts(output: str | None) -> float | None:
    """``volt=0.8500V`` -> 0.85"""
    return parse_temp(output)


def parse_clock_hz(output: str | None) -> int | None:
    """``frequency(48)=1500398464`` -> 1500398464 (0 means the block is gated)."""
    value = _value(output)
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def parse_mem_mb(output: str | None) -> int | None:
    """``gpu=76M`` -> 76"""
    value = _value(output)
    match = _NUMBER_RE.search(value) if value else None
    return int(float(match.group())) if match else None


def parse_throttled(output: str | None) -> int | None:
    """``throttled=0x50000`` -> 327680"""
    value = _value(output)
    try:
        return int(value, 16) if value is not None else None
    except ValueError:
        return None


def decode_throttled(raw: int) -> dict[str, object]:
    """Expand the get_throttled bitmask into named flags."""
    flags = {name: bool(raw & (1 << bit)) for bit, name in THROTTLE_BITS.items()}
    return {
        "raw": raw,
        "hex": hex(raw),
        "flags": flags,
        "active": any(flags[THROTTLE_BITS[b]] for b in (0, 1, 2, 3)),
        "occurred": any(flags[THROTTLE_BITS[b]] for b in (16, 17, 18, 19)),
    }


class VcGenCmd:
    """Thin subprocess wrapper; one instance per agent."""

    def __init__(self, path: str | None = None, timeout: float = 2.0) -> None:
        self.path = path or shutil.which("vcgencmd")
        self.timeout = timeout

    @property
    def available(self) -> bool:
        return self.path is not None

    def run(self, *args: str) -> str | None:
        if self.path is None:
            return None
        try:
            result = subprocess.run(
                [self.path, *args],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=True,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            # Debug, not warning: a missing reading recurs every sample.
            log.debug("vcgencmd %s failed: %s", " ".join(args), exc)
            return None
        except OSError as exc:
            log.warning("vcgencmd unusable (%s); disabling", exc)
            self.path = None
            return None
        return result.stdout.strip()

    def soc_temp(self) -> float | None:
        return parse_temp(self.run("measure_temp"))

    def throttled(self) -> dict[str, object] | None:
        raw = parse_throttled(self.run("get_throttled"))
        return decode_throttled(raw) if raw is not None else None

    def clocks_mhz(self) -> dict[str, float | None]:
        out: dict[str, float | None] = {}
        for clock in CLOCKS:
            hz = parse_clock_hz(self.run("measure_clock", clock))
            out[clock] = round(hz / 1_000_000, 1) if hz is not None else None
        return out

    def voltages(self) -> dict[str, float | None]:
        return {
            rail: parse_volts(self.run("measure_volts", rail)) for rail in VOLTAGE_RAILS
        }

    def mem_split_mb(self) -> dict[str, int | None]:
        return {
            "arm": parse_mem_mb(self.run("get_mem", "arm")),
            "gpu": parse_mem_mb(self.run("get_mem", "gpu")),
        }

    def firmware_version(self) -> str | None:
        return self.run("version")

    def bootloader_version(self) -> str | None:
        return self.run("bootloader_version")
