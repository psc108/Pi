"""Failed systemd units: inspect, restart or clear them from the dashboard.

The agent lists failed units itself (that needs no privilege). The helper only
acts on a unit that systemd reports as failed at the moment of the request, so
this is not a general "restart anything as root" switch: a unit that is
running, or was never loaded, is refused.
"""

from __future__ import annotations

import contextlib
import logging
import re
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from pimon.helper.config import UnitsConfig
from pimon.helper.protocol import HelperError

log = logging.getLogger("pimon.helper.units")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]

# Unit names as systemd writes them: escaped paths use "\x2d"-style escapes,
# and the root mount and slice are "-.mount" / "-.slice". Every command passes
# the name after "--", so a leading "-" can never be read as an option.
UNIT_PATTERN = (
    r"^[A-Za-z0-9:_.@\\-]{1,240}"
    r"\.(service|socket|timer|mount|automount|swap|path|target|device|scope|slice)$"
)
UNIT_RE = re.compile(UNIT_PATTERN)
# Types systemd can (re)start on request. Devices, scopes and slices cannot be
# started by hand: for those only clearing the failed state makes sense.
_RESTARTABLE = (
    "service", "socket", "timer", "mount", "automount", "swap", "path", "target",
)  # fmt: skip
# Restarting these does more harm than leaving them: the reason is shown.
_NO_RESTART = (
    (re.compile(r"^dbus(-broker)?\.service$"), "the D-Bus bus; reboot instead"),
    (re.compile(r"^user@\d+\.service$"), "a user's session manager; log out and in"),
    (re.compile(r"^(serial-)?getty@"), "a login console; reboot instead"),
    (
        re.compile(r"^pimon-helper@.*\.service$"),
        "one pimon request that already ended; clear it instead",
    ),
    (
        re.compile(r"^pimon-(deploy|os|stress|catalogue|kiwix)\.service$"),
        "a pimon job; start it again from its own card",
    ),
)
SHOW_PROPS = (
    "Id",
    "Description",
    "LoadState",
    "ActiveState",
    "SubState",
    "Result",
    "Type",
    "NRestarts",
    "InactiveEnterTimestamp",
    "StateChangeTimestamp",
    "FragmentPath",
    "TriggeredBy",
    "CanStart",
    "RefuseManualStart",
)
JOURNAL_LINES = 60
_MAX_OUTPUT = 12000


def _clip(text: str) -> str:
    text = text.strip()
    return text if len(text) <= _MAX_OUTPUT else "…" + text[-_MAX_OUTPUT:]


def _ts(value: str) -> float | None:
    """systemctl --timestamp=unix writes "@1734567890"; empty or 0 is never."""
    if value.startswith("@"):
        with contextlib.suppress(ValueError):
            return float(value[1:]) or None
    return None


def parse_show(text: str) -> list[dict[str, Any]]:
    """Parse `systemctl show` for one or more units (blank-line separated)."""
    units: list[dict[str, Any]] = []
    for block in re.split(r"\n\s*\n", text.strip()):
        props: dict[str, str] = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                props[key] = value
        if not props.get("Id"):
            continue
        try:
            restarts: int | None = int(props.get("NRestarts", ""))
        except ValueError:
            restarts = None
        units.append(
            {
                "unit": props["Id"],
                "description": props.get("Description") or None,
                "load_state": props.get("LoadState") or "unknown",
                "active_state": props.get("ActiveState") or "unknown",
                "sub_state": props.get("SubState") or None,
                "result": props.get("Result") or None,
                "type": props.get("Type") or None,
                "n_restarts": restarts,
                # When it went down; StateChange covers units with no
                # Inactive timestamp (e.g. devices).
                "failed_at": _ts(props.get("InactiveEnterTimestamp", ""))
                or _ts(props.get("StateChangeTimestamp", "")),
                "fragment_path": props.get("FragmentPath") or None,
                "triggered_by": props.get("TriggeredBy", "").split() or [],
                "can_start": props.get("CanStart") == "yes"
                and props.get("RefuseManualStart") != "yes",
            }
        )
    return units


def restart_refusal(unit: str, st: dict[str, Any]) -> str | None:
    """Why a failed unit cannot be restarted from the dashboard, or None."""
    for pattern, why in _NO_RESTART:
        if pattern.search(unit):
            return why
    kind = unit.rsplit(".", 1)[-1]
    if kind not in _RESTARTABLE:
        return f"a .{kind} unit cannot be started by hand; clear it instead"
    # Per-connection instances of an Accept=yes socket cannot run on their own.
    if "@" in unit and any(t.endswith(".socket") for t in st["triggered_by"]):
        return "one connection of a socket-activated service; clear it instead"
    if not st["can_start"]:
        return "systemd refuses to start it by hand; clear it instead"
    return None


def settled_ok(st: dict[str, Any]) -> bool:
    """Running, or a one-shot that ran and exited cleanly."""
    state = st["active_state"]
    if state in ("active", "reloading"):
        return True
    if state == "activating":
        # Restart= looping on failure shows as activating/auto-restart.
        return st["sub_state"] != "auto-restart"
    return state == "inactive" and st["result"] == "success"


class UnitsController:
    def __init__(
        self,
        cfg: UnitsConfig,
        runner: Runner,
        sleep: Callable[[float], None],
    ) -> None:
        self.cfg = cfg
        self._run_cmd = runner
        self._sleep = sleep

    # ------------------------------------------------------------ commands

    def _run(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._run_cmd(cmd, timeout)
        except FileNotFoundError as exc:
            raise HelperError("failed", f"command not found: {cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise HelperError(
                "timeout", f"{' '.join(cmd)} timed out after {timeout:.0f}s"
            ) from exc

    @staticmethod
    def _output(proc: subprocess.CompletedProcess[str]) -> str:
        return _clip(
            "\n".join(p for p in (proc.stdout, proc.stderr) if p and p.strip())
        )

    @staticmethod
    def check_name(unit: Any) -> str:
        if not isinstance(unit, str) or not UNIT_RE.match(unit):
            raise HelperError("invalid", f"invalid unit name {unit!r}")
        return unit

    def show(self, unit: str) -> dict[str, Any]:
        proc = self._run(
            [
                "systemctl",
                "show",
                "--timestamp=unix",
                "--property=" + ",".join(SHOW_PROPS),
                "--",
                unit,
            ],
            15.0,
        )
        parsed = parse_show(proc.stdout)
        if proc.returncode != 0 or not parsed:
            raise HelperError(
                "failed",
                f"systemctl show {unit} exited {proc.returncode}",
                {"output": self._output(proc)},
            )
        st = parsed[0]
        if st["load_state"] == "not-found":
            raise HelperError("not_found", f"{unit} is not a unit on this node")
        return st

    def journal(self, unit: str, lines: int = JOURNAL_LINES) -> str:
        with contextlib.suppress(HelperError):
            proc = self._run(
                [
                    "journalctl",
                    f"--unit={unit}",
                    "--boot",
                    "--lines",
                    str(lines),
                    "--no-pager",
                    "--output=short-iso",
                ],
                20.0,
            )
            return self._output(proc)
        return ""

    def _status_text(self, unit: str) -> str:
        # Exits 3 for a stopped or failed unit: that is the point, not an error.
        with contextlib.suppress(HelperError):
            proc = self._run(
                ["systemctl", "status", "--no-pager", "--lines=0", "--", unit], 15.0
            )
            return self._output(proc)
        return ""

    def _must_be_failed(self, unit: str) -> dict[str, Any]:
        st = self.show(unit)
        if st["active_state"] != "failed":
            raise HelperError(
                "conflict",
                f"{unit} is no longer failed (it is {st['active_state']}); "
                "refresh the list",
                {"status": st},
            )
        return st

    # ------------------------------------------------------------ ops

    def inspect(self, unit: Any) -> dict[str, Any]:
        unit = self.check_name(unit)
        st = self.show(unit)
        refusal = restart_refusal(unit, st)
        return {
            "unit": unit,
            "status": st,
            "status_text": self._status_text(unit),
            "journal": self.journal(unit),
            "can_restart": refusal is None,
            "restart_refusal": refusal,
        }

    def restart(self, unit: Any) -> dict[str, Any]:
        unit = self.check_name(unit)
        st = self._must_be_failed(unit)
        refusal = restart_refusal(unit, st)
        if refusal is not None:
            raise HelperError("forbidden", f"{unit} is not restarted here: {refusal}")
        # Clearing first resets the start-rate counter: a unit that hit
        # start-limit-hit would otherwise refuse the restart outright.
        self._run(["systemctl", "reset-failed", "--", unit], 15.0)
        proc = self._run(["systemctl", "restart", "--", unit], self.cfg.timeout_s)
        output = self._output(proc)
        if proc.returncode == 0:
            self._sleep(self.cfg.settle_s)
        st = self.show(unit)
        if proc.returncode != 0 or not settled_ok(st):
            why = (
                f"systemctl restart exited {proc.returncode}"
                if proc.returncode != 0
                else f"it is {st['active_state']}"
                + (f" ({st['sub_state']})" if st["sub_state"] else "")
                + f" {self.cfg.settle_s:g}s later"
            )
            raise HelperError(
                "failed",
                f"{unit} did not come back: {why}",
                {"output": output, "status": st, "journal": self.journal(unit)},
            )
        log.info("restarted failed unit %s: now %s", unit, st["active_state"])
        return {"unit": unit, "action": "restart", "output": output, "status": st}

    def reset(self, unit: Any) -> dict[str, Any]:
        unit = self.check_name(unit)
        self._must_be_failed(unit)
        proc = self._run(["systemctl", "reset-failed", "--", unit], 15.0)
        if proc.returncode != 0:
            raise HelperError(
                "failed",
                f"systemctl reset-failed {unit} exited {proc.returncode}",
                {"output": self._output(proc)},
            )
        log.info("cleared failed state of %s", unit)
        try:
            st: dict[str, Any] | None = self.show(unit)
        except HelperError as exc:
            # Transient units (run-*.scope, one-off services) are unloaded as
            # soon as their failure is cleared: that is success.
            if exc.code != "not_found":
                raise
            st = None
        return {"unit": unit, "action": "reset", "status": st}
