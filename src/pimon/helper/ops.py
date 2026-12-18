"""Operations the privileged helper performs, each bounded by HelperConfig."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pimon.helper.capture import CaptureController
from pimon.helper.catalogue import CatalogueController
from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig, ServiceConfig
from pimon.helper.deploy import Deployer
from pimon.helper.imaging import ImageWriter
from pimon.helper.kismet import KismetController
from pimon.helper.kiwix import KiwixController
from pimon.helper.osupdate import OsUpdater
from pimon.helper.protocol import HelperError
from pimon.helper.router import RouterController
from pimon.helper.stress import StressTester
from pimon.helper.units import UnitsController
from pimon.helper.wifi import Wifi
from pimon.helper.wtools import WToolsController

log = logging.getLogger(__name__)

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]

LIFECYCLE_ACTIONS = ("start", "stop", "restart", "reload")
UNBOUND_ACTIONS = ("flush_all", "flush_zone")
APPLY_MODES = ("none", "reload", "restart")
_SHOW_PROPS = (
    "Description",
    "LoadState",
    "ActiveState",
    "SubState",
    "UnitFileState",
    "MainPID",
    "NRestarts",
    "ActiveEnterTimestamp",
)
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_ZONE_RE = re.compile(
    r"^(?:\.|(?:[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?\.?)$"
)
_STATS_PREFIXES = ("total.", "time.", "num.", "mem.", "unwanted.", "msg.", "rrset.")
_MAX_STATS = 400
_MAX_OUTPUT = 8000
# systemd gives socket-activated services a minimal environment; pin it anyway.
_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "SYSTEMD_COLORS": "0",
    "SYSTEMD_PAGER": "",
}


def run_command(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=_ENV,
        stdin=subprocess.DEVNULL,
    )


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clip(text: str) -> str:
    text = text.strip()
    return text if len(text) <= _MAX_OUTPUT else "…" + text[-_MAX_OUTPUT:]


def parse_systemctl_show(text: str) -> dict[str, Any]:
    props: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key] = value

    def as_int(key: str) -> int | None:
        try:
            return int(props.get(key, ""))
        except ValueError:
            return None

    since: float | None = None
    ts = props.get("ActiveEnterTimestamp", "")
    if ts.startswith("@"):
        with contextlib.suppress(ValueError):
            since = float(ts[1:]) or None
    main_pid = as_int("MainPID")
    return {
        "description": props.get("Description") or None,
        "load_state": props.get("LoadState") or "unknown",
        "active_state": props.get("ActiveState") or "unknown",
        "sub_state": props.get("SubState") or None,
        "unit_file_state": props.get("UnitFileState") or None,
        "main_pid": main_pid or None,
        "n_restarts": as_int("NRestarts"),
        "active_since": since,
    }


def parse_unbound_stats(text: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep or not key.startswith(_STATS_PREFIXES):
            continue
        try:
            out[key] = float(value)
        except ValueError:
            continue
        if len(out) >= _MAX_STATS:
            break
    return out


class Helper:
    def __init__(
        self,
        cfg: HelperConfig,
        runner: Runner = run_command,
        sleep: Callable[[float], None] = time.sleep,
        config_path: Path = DEFAULT_CONFIG_PATH,
        deployer: Deployer | None = None,
        os_updater: OsUpdater | None = None,
        stress: StressTester | None = None,
        imaging: ImageWriter | None = None,
        wifi: Wifi | None = None,
        kismet: KismetController | None = None,
        wtools: WToolsController | None = None,
        capture: CaptureController | None = None,
        router: RouterController | None = None,
        catalogue: CatalogueController | None = None,
        kiwix: KiwixController | None = None,
        units: UnitsController | None = None,
    ) -> None:
        self.cfg = cfg
        self._run_cmd = runner
        self._sleep = sleep
        if deployer is None and cfg.deploy is not None:
            deployer = Deployer(cfg.deploy, runner, config_path)
        self.deployer = deployer
        if os_updater is None and cfg.os_updates.enabled:
            os_updater = OsUpdater(cfg.os_updates, runner, config_path)
        self.os_updater = os_updater
        if stress is None and cfg.stress.enabled:
            stress = StressTester(cfg.stress, runner, config_path)
        self.stress = stress
        if imaging is None and cfg.imaging.enabled:
            imaging = ImageWriter(cfg.imaging, runner, config_path)
        self.imaging = imaging
        if wifi is None and cfg.wifi.enabled:
            wifi = Wifi(cfg.wifi, runner, sleep=sleep)
        self.wifi = wifi
        if kismet is None and cfg.kismet.enabled:
            kismet = KismetController(cfg.kismet, runner, config_path, wifi=wifi)
        self.kismet = kismet
        if capture is None and cfg.capture.enabled:
            kismet_busy = kismet.claimed_radio if kismet is not None else (lambda: None)
            capture = CaptureController(
                cfg.capture, runner, config_path, wifi=wifi, kismet_busy=kismet_busy
            )
        self.capture = capture
        # Kismet must refuse to start on a radio a capture holds, and vice versa.
        if kismet is not None and capture is not None:
            kismet.capture_busy = capture.claimed_radio
        # The Wi-Fi card leaves a radio either tool has claimed alone.
        if wifi is not None and (kismet is not None or capture is not None):

            def _claimed() -> str | None:
                for tool in (kismet, capture):
                    if tool is not None:
                        rid = tool.claimed_radio()
                        if rid:
                            return rid
                return None

            wifi.capture_claim = _claimed
        if wtools is None and cfg.wtools.enabled:
            wtools = WToolsController(cfg.wtools, runner, config_path)
        self.wtools = wtools
        if router is None and cfg.router.enabled:
            router = RouterController(cfg.router)
        self.router = router
        self.catalogue = catalogue or CatalogueController(
            cfg.catalogue, runner, config_path
        )
        if kiwix is None and cfg.kiwix.enabled:
            kiwix = KiwixController(
                cfg.kiwix, runner, self.catalogue.kiwix_library_dir, config_path
            )
        self.kiwix = kiwix
        if units is None and cfg.units.enabled:
            units = UnitsController(cfg.units, runner, sleep)
        self.units = units

    # ------------------------------------------------------------ dispatch

    def handle(self, request: Any) -> dict[str, Any]:
        try:
            if not isinstance(request, dict):
                raise HelperError("invalid", "request must be a JSON object")
            op = request.get("op")
            handler = {
                "list_services": self._op_list,
                "describe": self._op_describe,
                "action": self._op_action,
                "read_file": self._op_read_file,
                "write_file": self._op_write_file,
                "deploy_status": self._op_deploy_status,
                "deploy_check": self._op_deploy_check,
                "deploy_start": self._op_deploy_start,
                "os_status": self._op_os_status,
                "os_start": self._op_os_start,
                "os_reboot": self._op_os_reboot,
                "unit_inspect": self._op_unit_inspect,
                "unit_restart": self._op_unit_restart,
                "unit_reset": self._op_unit_reset,
                "stress_status": self._op_stress_status,
                "stress_start": self._op_stress_start,
                "stress_stop": self._op_stress_stop,
                "image_disks": self._op_image_disks,
                "image_status": self._op_image_status,
                "image_start": self._op_image_start,
                "image_stop": self._op_image_stop,
                "wifi_status": self._op_wifi_status,
                "wifi_scan": self._op_wifi_scan,
                "wifi_survey": self._op_wifi_survey,
                "wifi_apply": self._op_wifi_apply,
                "wifi_country": self._op_wifi_country,
                "wifi_probe": self._op_wifi_probe,
                "kismet_status": self._op_kismet_status,
                "kismet_start": self._op_kismet_start,
                "kismet_stop": self._op_kismet_stop,
                "kismet_install": self._op_kismet_install,
                "kismet_graph": self._op_kismet_graph,
                "wtools_status": self._op_wtools_status,
                "wtools_install": self._op_wtools_install,
                "wtools_remove": self._op_wtools_remove,
                "catalogue_status": self._op_catalogue_status,
                "catalogue_install": self._op_catalogue_install,
                "catalogue_remove": self._op_catalogue_remove,
                "kiwix_status": self._op_kiwix_status,
                "kiwix_download": self._op_kiwix_download,
                "kiwix_cancel": self._op_kiwix_cancel,
                "kiwix_delete": self._op_kiwix_delete,
                "capture_status": self._op_capture_status,
                "capture_start": self._op_capture_start,
                "capture_stop": self._op_capture_stop,
                "capture_delete": self._op_capture_delete,
                "capture_analyze": self._op_capture_analyze,
                "capture_inspect": self._op_capture_inspect,
                "capture_graph": self._op_capture_graph,
                "capture_devices": self._op_capture_devices,
                "capture_auth": self._op_capture_auth,
                "capture_owned_list": self._op_capture_owned_list,
                "capture_owned_add": self._op_capture_owned_add,
                "capture_owned_remove": self._op_capture_owned_remove,
                "capture_keys_list": self._op_capture_keys_list,
                "capture_keys_add": self._op_capture_keys_add,
                "capture_keys_remove": self._op_capture_keys_remove,
                "router_config_get": self._op_router_config_get,
                "router_config_set": self._op_router_config_set,
                "router_config_clear": self._op_router_config_clear,
                "router_status": self._op_router_status,
                "router_clients": self._op_router_clients,
                "router_wifi": self._op_router_wifi,
                "router_portmappings": self._op_router_portmappings,
                "router_reboot": self._op_router_reboot,
                "router_ssid_enabled": self._op_router_ssid_enabled,
                "router_radio_enabled": self._op_router_radio_enabled,
                "router_ssid_name": self._op_router_ssid_name,
                "router_passphrase": self._op_router_passphrase,
                "router_pf_add": self._op_router_pf_add,
                "router_pf_delete": self._op_router_pf_delete,
                "router_firewall": self._op_router_firewall,
                "router_fw_security": self._op_router_fw_security,
                "router_fw_rule_add": self._op_router_fw_rule_add,
                "router_fw_rule_set": self._op_router_fw_rule_set,
                "router_fw_rule_delete": self._op_router_fw_rule_delete,
                "router_backup_list": self._op_router_backup_list,
                "router_backup_create": self._op_router_backup_create,
                "router_backup_restore_fw": self._op_router_backup_restore_fw,
                "router_blocks": self._op_router_blocks,
                "router_block": self._op_router_block,
                "router_unblock": self._op_router_unblock,
                "router_reconcile": self._op_router_reconcile,
                "router_pause": self._op_router_pause,
                "router_schedule_add": self._op_router_schedule_add,
                "router_schedule_delete": self._op_router_schedule_delete,
                "router_schedule_enable": self._op_router_schedule_enable,
            }.get(op if isinstance(op, str) else "")
            if handler is None:
                raise HelperError("invalid", f"unknown op {op!r}")
            return {"ok": True, "result": handler(request)}
        except HelperError as exc:
            return exc.to_response()
        except Exception:  # noqa: BLE001 - never leave the caller without an answer
            log.exception("helper request failed")
            return HelperError(
                "internal", "internal helper error; see journal"
            ).to_response()

    # ------------------------------------------------------------ lookups

    def _service(self, request: dict[str, Any]) -> tuple[str, ServiceConfig]:
        name = request.get("service")
        svc = self.cfg.services.get(name) if isinstance(name, str) else None
        if svc is None:
            raise HelperError(
                "not_found", f"service {name!r} is not managed on this node"
            )
        return name, svc  # type: ignore[return-value]

    @staticmethod
    def _file(svc: ServiceConfig, request: dict[str, Any]) -> tuple[str, Path]:
        file_id = request.get("file")
        path = svc.config_files.get(file_id) if isinstance(file_id, str) else None
        if path is None:
            raise HelperError("not_found", f"config file {file_id!r} is not managed")
        return file_id, path  # type: ignore[return-value]

    @staticmethod
    def actions(svc: ServiceConfig) -> list[str]:
        extra = list(UNBOUND_ACTIONS) if svc.kind == "unbound" else []
        return [*LIFECYCLE_ACTIONS, *extra]

    # ------------------------------------------------------------ commands

    def _run(
        self, cmd: Sequence[str], timeout: float = 60.0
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

    def status(self, svc: ServiceConfig) -> dict[str, Any]:
        proc = self._run(
            [
                "systemctl",
                "show",
                svc.unit,
                "--timestamp=unix",
                "--property=" + ",".join(_SHOW_PROPS),
            ],
            15.0,
        )
        return {"unit": svc.unit, **parse_systemctl_show(proc.stdout)}

    def _journal(self, svc: ServiceConfig) -> str:
        with contextlib.suppress(HelperError):
            proc = self._run(
                [
                    "journalctl",
                    "-u",
                    svc.unit,
                    "-n",
                    "25",
                    "--no-pager",
                    "-o",
                    "short-iso",
                ],
                15.0,
            )
            return self._output(proc)
        return ""

    def _wait_active(self, svc: ServiceConfig) -> dict[str, Any]:
        """Let the unit settle, then insist it is still running."""
        self._sleep(svc.settle_s)
        st = self.status(svc)
        if st["active_state"] != "active":
            raise HelperError(
                "failed",
                f"{svc.unit} is {st['active_state']} after the change",
                {"status": st, "journal": self._journal(svc)},
            )
        return st

    def _systemctl(self, svc: ServiceConfig, verb: str) -> str:
        cmd = (
            svc.effective_reload_command()
            if verb == "reload"
            else ["systemctl", verb, svc.unit]
        )
        proc = self._run(cmd, 120.0)
        if proc.returncode != 0:
            raise HelperError(
                "failed",
                f"{' '.join(cmd)} exited {proc.returncode}",
                {"output": self._output(proc), "journal": self._journal(svc)},
            )
        return self._output(proc)

    def _unbound_control(
        self, svc: ServiceConfig, *args: str, timeout: float = 30.0
    ) -> str:
        proc = self._run([*svc.control_command, *args], timeout)
        if proc.returncode != 0:
            raise HelperError(
                "failed",
                f"unbound-control {args[0]} failed (is remote-control enabled?)",
                {"output": self._output(proc)},
            )
        return self._output(proc)

    def stats(self, svc: ServiceConfig) -> dict[str, Any]:
        try:
            out = self._unbound_control(svc, "stats_noreset", timeout=15.0)
        except HelperError as exc:
            return {
                "available": False,
                "error": exc.message,
                "output": exc.detail.get("output"),
            }
        return {"available": True, "values": parse_unbound_stats(out)}

    # ------------------------------------------------------------ ops

    def _describe(
        self, name: str, svc: ServiceConfig, with_stats: bool
    ) -> dict[str, Any]:
        st = self.status(svc)
        out: dict[str, Any] = {
            "name": name,
            "kind": svc.kind,
            "unit": svc.unit,
            "status": st,
            "actions": self.actions(svc),
            "files": {fid: str(p) for fid, p in svc.config_files.items()},
            "validates": svc.effective_validate_command() is not None,
        }
        if with_stats and svc.kind == "unbound":
            out["stats"] = (
                self.stats(svc)
                if st["active_state"] == "active"
                else {"available": False, "error": "unbound is not running"}
            )
        return out

    def _op_list(self, _: dict[str, Any]) -> dict[str, Any]:
        return {
            "services": [
                self._describe(name, svc, with_stats=False)
                for name, svc in self.cfg.services.items()
            ]
        }

    def _op_describe(self, request: dict[str, Any]) -> dict[str, Any]:
        name, svc = self._service(request)
        return self._describe(name, svc, with_stats=True)

    def _op_action(self, request: dict[str, Any]) -> dict[str, Any]:
        name, svc = self._service(request)
        action = request.get("action")
        if action not in self.actions(svc):
            raise HelperError("invalid", f"action {action!r} not available for {name}")
        with self._lock():
            if action in LIFECYCLE_ACTIONS:
                output = self._systemctl(svc, action)
                st = self.status(svc) if action == "stop" else self._wait_active(svc)
            elif action == "flush_all":
                # Flushing the root zone drops every cached rrset and message.
                output = self._unbound_control(svc, "flush_zone", ".")
                st = self.status(svc)
            else:
                zone = request.get("zone")
                if (
                    not isinstance(zone, str)
                    or len(zone) > 253
                    or not _ZONE_RE.match(zone)
                ):
                    raise HelperError("invalid", f"invalid zone name {zone!r}")
                output = self._unbound_control(svc, "flush_zone", zone)
                st = self.status(svc)
        log.info("action %s on %s: ok", action, name)
        return {"action": action, "output": output, "status": st}

    def _op_read_file(self, request: dict[str, Any]) -> dict[str, Any]:
        _, svc = self._service(request)
        file_id, path = self._file(svc, request)
        data = self._read(path)
        try:
            content = (data or b"").decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HelperError("invalid", f"{path} is not UTF-8 text") from exc
        return {
            "file": file_id,
            "path": str(path),
            "exists": data is not None,
            "content": content,
            "sha256": sha256(data or b""),
        }

    def _op_write_file(self, request: dict[str, Any]) -> dict[str, Any]:
        name, svc = self._service(request)
        file_id, path = self._file(svc, request)
        content = request.get("content")
        expected = request.get("expected_sha256")
        apply = request.get("apply", "reload")
        if not isinstance(content, str):
            raise HelperError("invalid", "content must be a string")
        if expected is not None and (
            not isinstance(expected, str) or not _SHA_RE.match(expected)
        ):
            raise HelperError(
                "invalid", "expected_sha256 must be 64 lowercase hex chars"
            )
        if apply not in APPLY_MODES:
            raise HelperError(
                "invalid", f"apply must be one of {', '.join(APPLY_MODES)}"
            )
        data = content.replace("\r\n", "\n").encode("utf-8")
        if data and not data.endswith(b"\n"):
            data += b"\n"
        if len(data) > self.cfg.max_file_bytes:
            raise HelperError(
                "invalid", f"file exceeds {self.cfg.max_file_bytes} bytes"
            )
        if b"\x00" in data:
            raise HelperError("invalid", "file contains NUL bytes")

        with self._lock():
            old = self._read(path)
            current = sha256(old or b"")
            if expected is not None and expected != current:
                raise HelperError(
                    "conflict",
                    f"{path} changed since it was read",
                    {"current_sha256": current},
                )
            backup = self._backup(name, file_id, old) if old is not None else None
            self._atomic_write(path, data)
            log.info(
                "wrote %s for %s (%d bytes, backup %s)", path, name, len(data), backup
            )

            try:
                validation = self._validate(svc)
            except HelperError:
                self._restore(path, old)
                log.warning("validation rejected new %s; restored previous", path)
                raise

            applied: dict[str, Any] = {"mode": apply}
            if apply != "none":
                try:
                    applied.update(self._apply(svc, apply))
                except HelperError as exc:
                    self._restore(path, old)
                    recovery = self._recover(svc)
                    log.error("%s failed after writing %s; rolled back", apply, path)
                    raise HelperError(
                        "failed",
                        f"{exc.message}; previous config restored",
                        {**exc.detail, "rolled_back": True, "recovery": recovery},
                    ) from exc

        return {
            "file": file_id,
            "path": str(path),
            "sha256": sha256(data),
            "previous_sha256": current,
            "changed": data != (old or b""),
            "backup": str(backup) if backup else None,
            "validation": validation,
            "applied": applied,
        }

    # ------------------------------------------------------------ deploy

    def _deploy(self) -> Deployer:
        if self.deployer is None:
            raise HelperError(
                "not_found", "deploy is not configured in helper.yaml on this node"
            )
        return self.deployer

    def _op_deploy_status(self, _: dict[str, Any]) -> dict[str, Any]:
        if self.deployer is None:
            return {"configured": False}
        return self.deployer.status()

    def _op_deploy_check(self, _: dict[str, Any]) -> dict[str, Any]:
        deployer = self._deploy()
        with self._lock():
            return deployer.check()

    def _op_deploy_start(self, request: dict[str, Any]) -> dict[str, Any]:
        deployer = self._deploy()
        with self._lock():
            return deployer.start(request.get("target"))

    # ------------------------------------------------------------ OS updates

    def _os(self) -> OsUpdater:
        if self.os_updater is None:
            raise HelperError("forbidden", "OS updates are disabled in helper.yaml")
        return self.os_updater

    def _op_os_status(self, _: dict[str, Any]) -> dict[str, Any]:
        if self.os_updater is None:
            return {"configured": False}
        return self.os_updater.status()

    def _op_os_start(self, request: dict[str, Any]) -> dict[str, Any]:
        updater = self._os()
        with self._lock():
            return updater.start(request.get("action"), request.get("units"))

    def _op_os_reboot(self, _: dict[str, Any]) -> dict[str, Any]:
        updater = self._os()
        with self._lock():
            return updater.reboot()

    # ------------------------------------------------------------ failed units

    def _units(self) -> UnitsController:
        if self.units is None:
            raise HelperError(
                "forbidden", "failed-unit control is disabled in helper.yaml"
            )
        return self.units

    def _op_unit_inspect(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._units().inspect(request.get("unit"))

    def _op_unit_restart(self, request: dict[str, Any]) -> dict[str, Any]:
        units = self._units()
        with self._lock():
            return units.restart(request.get("unit"))

    def _op_unit_reset(self, request: dict[str, Any]) -> dict[str, Any]:
        units = self._units()
        with self._lock():
            return units.reset(request.get("unit"))

    # ------------------------------------------------------------ stress test

    def _stress(self) -> StressTester:
        if self.stress is None:
            raise HelperError("forbidden", "stress tests are disabled in helper.yaml")
        return self.stress

    def _op_stress_status(self, _: dict[str, Any]) -> dict[str, Any]:
        if self.stress is None:
            return {"configured": False}
        return self.stress.status()

    def _op_stress_start(self, request: dict[str, Any]) -> dict[str, Any]:
        tester = self._stress()
        with self._lock():
            return tester.start(request)

    def _op_stress_stop(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._stress().stop()

    def _imaging(self) -> ImageWriter:
        if self.imaging is None:
            raise HelperError("forbidden", "image writing is disabled in helper.yaml")
        return self.imaging

    def _op_image_disks(self, _: dict[str, Any]) -> dict[str, Any]:
        return {"disks": self._imaging().disks()}

    def _op_image_status(self, _: dict[str, Any]) -> dict[str, Any]:
        if self.imaging is None:
            return {"configured": False}
        return self.imaging.status()

    def _op_image_start(self, request: dict[str, Any]) -> dict[str, Any]:
        writer = self._imaging()
        with self._lock():
            return writer.start(request)

    def _op_image_stop(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._imaging().stop()

    # ------------------------------------------------------------ Wi-Fi

    def _wifi(self) -> Wifi:
        if self.wifi is None:
            raise HelperError(
                "forbidden", "Wi-Fi management is disabled in helper.yaml"
            )
        return self.wifi

    def _op_wifi_status(self, _: dict[str, Any]) -> dict[str, Any]:
        if self.wifi is None:
            return {"configured": False}
        return self.wifi.status()

    def _op_wifi_scan(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._wifi().scan(request.get("radio"))

    def _op_wifi_survey(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._wifi().survey(request.get("radio"), request.get("passes", 3))

    def _op_wifi_apply(self, request: dict[str, Any]) -> dict[str, Any]:
        wifi = self._wifi()
        with self._lock():
            return wifi.apply(request)

    def _op_wifi_country(self, request: dict[str, Any]) -> dict[str, Any]:
        wifi = self._wifi()
        with self._lock():
            return wifi.set_country(request.get("country"))

    def _op_wifi_probe(self, request: dict[str, Any]) -> dict[str, Any]:
        wifi = self._wifi()
        with self._lock():
            return wifi.probe(request)

    # ------------------------------------------------------------ Kismet

    def _kismet(self) -> KismetController:
        if self.kismet is None:
            raise HelperError("forbidden", "Kismet is disabled in helper.yaml")
        return self.kismet

    def _op_kismet_status(self, _: dict[str, Any]) -> dict[str, Any]:
        if self.kismet is None:
            return {"configured": False}
        return self.kismet.status()

    def _op_kismet_start(self, request: dict[str, Any]) -> dict[str, Any]:
        kismet = self._kismet()
        with self._lock():
            return kismet.start(request)

    def _op_kismet_stop(self, _: dict[str, Any]) -> dict[str, Any]:
        kismet = self._kismet()
        with self._lock():
            return kismet.stop()

    def _op_kismet_install(self, _: dict[str, Any]) -> dict[str, Any]:
        kismet = self._kismet()
        with self._lock():
            return kismet.install()

    def _op_kismet_graph(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._kismet().live_graph()

    # ------------------------------------------------------------ catalogue

    def _op_catalogue_status(self, _: dict[str, Any]) -> dict[str, Any]:
        if not self.cfg.catalogue.enabled:
            raise HelperError("forbidden", "the catalogue is disabled in helper.yaml")
        return self.catalogue.status()

    def _op_catalogue_install(self, request: dict[str, Any]) -> dict[str, Any]:
        with self._lock():
            return self.catalogue.install(
                request.get("item"),
                request.get("revision"),
                request.get("options"),
                request.get("allow_from"),
            )

    def _op_catalogue_remove(self, request: dict[str, Any]) -> dict[str, Any]:
        with self._lock():
            return self.catalogue.remove(request.get("item"), request.get("revision"))

    # ------------------------------------------------------------ kiwix

    def _kiwix(self) -> KiwixController:
        if self.kiwix is None:
            raise HelperError("forbidden", "ZIM downloads are disabled in helper.yaml")
        return self.kiwix

    def _op_kiwix_status(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._kiwix().status()

    def _op_kiwix_download(self, request: dict[str, Any]) -> dict[str, Any]:
        kiwix = self._kiwix()
        with self._lock():
            return kiwix.download(request.get("paths"))

    def _op_kiwix_cancel(self, _: dict[str, Any]) -> dict[str, Any]:
        kiwix = self._kiwix()
        with self._lock():
            return kiwix.cancel()

    def _op_kiwix_delete(self, request: dict[str, Any]) -> dict[str, Any]:
        kiwix = self._kiwix()
        with self._lock():
            return kiwix.delete(request.get("file"), request.get("partial", False))

    # ------------------------------------------------------------ wireless tools

    def _wtools(self) -> WToolsController:
        if self.wtools is None:
            raise HelperError("forbidden", "wireless tools are disabled in helper.yaml")
        return self.wtools

    def _op_wtools_status(self, _: dict[str, Any]) -> dict[str, Any]:
        if self.wtools is None:
            raise HelperError("forbidden", "wireless tools are disabled in helper.yaml")
        return self.wtools.status()

    def _op_wtools_install(self, request: dict[str, Any]) -> dict[str, Any]:
        wtools = self._wtools()
        with self._lock():
            return wtools.install(request.get("tools"))

    def _op_wtools_remove(self, request: dict[str, Any]) -> dict[str, Any]:
        wtools = self._wtools()
        with self._lock():
            return wtools.remove(request.get("tools"))

    # ------------------------------------------------------------ packet capture

    def _capture(self) -> CaptureController:
        if self.capture is None:
            raise HelperError("forbidden", "packet capture is disabled in helper.yaml")
        return self.capture

    def _op_capture_status(self, _: dict[str, Any]) -> dict[str, Any]:
        if self.capture is None:
            raise HelperError("forbidden", "packet capture is disabled in helper.yaml")
        return self.capture.status()

    def _op_capture_start(self, request: dict[str, Any]) -> dict[str, Any]:
        capture = self._capture()
        with self._lock():
            return capture.start(request)

    def _op_capture_stop(self, _: dict[str, Any]) -> dict[str, Any]:
        capture = self._capture()
        with self._lock():
            return capture.stop()

    def _op_capture_delete(self, request: dict[str, Any]) -> dict[str, Any]:
        capture = self._capture()
        with self._lock():
            return capture.delete(request.get("name"))

    def _op_capture_analyze(self, request: dict[str, Any]) -> dict[str, Any]:
        capture = self._capture()
        with self._lock():
            return capture.analyze(request.get("name"))

    def _op_capture_inspect(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._capture().inspect(request)

    def _op_capture_graph(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._capture().graph(request.get("name"))

    def _op_capture_devices(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._capture().devices(request.get("name"))

    def _op_capture_auth(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._capture().auth(request.get("name"))

    def _op_capture_owned_list(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._capture().owned_list()

    def _op_capture_owned_add(self, request: dict[str, Any]) -> dict[str, Any]:
        capture = self._capture()
        with self._lock():
            return capture.owned_add(
                request.get("kind"), request.get("value"), request.get("label", "")
            )

    def _op_capture_owned_remove(self, request: dict[str, Any]) -> dict[str, Any]:
        capture = self._capture()
        with self._lock():
            return capture.owned_remove(request.get("kind"), request.get("value"))

    def _op_capture_keys_list(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._capture().keys_list()

    def _op_capture_keys_add(self, request: dict[str, Any]) -> dict[str, Any]:
        capture = self._capture()
        with self._lock():
            return capture.keys_add(request.get("ssid"), request.get("passphrase"))

    def _op_capture_keys_remove(self, request: dict[str, Any]) -> dict[str, Any]:
        capture = self._capture()
        with self._lock():
            return capture.keys_remove(request.get("ssid"))

    # ------------------------------------------------------------ router (USP)

    def _router(self) -> RouterController:
        if self.router is None:
            raise HelperError(
                "forbidden", "router administration is disabled in helper.yaml"
            )
        return self.router

    def _op_router_config_get(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._router().config_get()

    def _op_router_config_set(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.config_set(request.get("config") or {})

    def _op_router_config_clear(self, _: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.config_clear()

    def _op_router_status(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._router().status()

    def _op_router_clients(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._router().clients()

    def _op_router_wifi(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._router().wifi()

    def _op_router_portmappings(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._router().portmappings()

    def _op_router_reboot(self, _: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.reboot()

    def _op_router_ssid_enabled(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.set_ssid_enabled(
                int(request.get("index")), bool(request.get("enabled"))
            )

    def _op_router_radio_enabled(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.set_radio_enabled(
                int(request.get("index")), bool(request.get("enabled"))
            )

    def _op_router_ssid_name(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.set_ssid_name(
                int(request.get("index")), str(request.get("name") or "")
            )

    def _op_router_passphrase(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.set_wifi_passphrase(
                int(request.get("index")), str(request.get("passphrase") or "")
            )

    def _op_router_pf_add(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.port_forward_add(
                external_port=int(request.get("external_port")),
                internal_ip=str(request.get("internal_ip") or ""),
                internal_port=int(request.get("internal_port")),
                protocol=str(request.get("protocol") or "TCP"),
                description=str(request.get("description") or ""),
            )

    def _op_router_pf_delete(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.port_forward_delete(int(request.get("index")))

    def _op_router_firewall(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._router().firewall()

    def _op_router_fw_security(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        syn = request.get("synflood")
        clamp = request.get("portclamping")
        with self._lock():
            return router.set_firewall_security(
                synflood=None if syn is None else bool(syn),
                portclamping=None if clamp is None else bool(clamp),
            )

    def _op_router_fw_rule_add(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.firewall_add_rule(
                int(request.get("chain")), dict(request.get("params") or {})
            )

    def _op_router_fw_rule_set(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.firewall_set_rule(
                int(request.get("chain")),
                int(request.get("index")),
                dict(request.get("params") or {}),
            )

    def _op_router_fw_rule_delete(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.firewall_delete_rule(
                int(request.get("chain")), int(request.get("index"))
            )

    def _op_router_backup_list(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._router().backup_list()

    def _op_router_backup_create(self, _: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.backup_create()

    def _op_router_backup_restore_fw(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.backup_restore_firewall(
                str(request.get("file") or ""), bool(request.get("apply"))
            )

    def _op_router_blocks(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._router().blocks_list()

    def _op_router_block(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.block_client(str(request.get("mac") or ""))

    def _op_router_unblock(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.unblock_client(str(request.get("mac") or ""))

    def _op_router_reconcile(self, _: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.reconcile()

    def _op_router_pause(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.pause_client(
                str(request.get("mac") or ""), int(request.get("minutes") or 0)
            )

    def _op_router_schedule_add(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.schedule_add(
                str(request.get("mac") or ""),
                str(request.get("days") or ""),
                request.get("start"),
                request.get("end"),
                str(request.get("label") or ""),
            )

    def _op_router_schedule_delete(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.schedule_delete(str(request.get("id") or ""))

    def _op_router_schedule_enable(self, request: dict[str, Any]) -> dict[str, Any]:
        router = self._router()
        with self._lock():
            return router.schedule_set_enabled(
                str(request.get("id") or ""), bool(request.get("enabled"))
            )

    # ------------------------------------------------------------ write path

    def _validate(self, svc: ServiceConfig) -> dict[str, Any]:
        cmd = svc.effective_validate_command()
        if cmd is None:
            return {"ran": False}
        proc = self._run(cmd, 60.0)
        output = self._output(proc)
        if proc.returncode != 0:
            raise HelperError(
                "rejected",
                "new config failed validation; nothing was changed",
                {"command": " ".join(cmd), "output": output},
            )
        return {"ran": True, "command": " ".join(cmd), "output": output}

    def _apply(self, svc: ServiceConfig, mode: str) -> dict[str, Any]:
        if mode == "reload" and self.status(svc)["active_state"] != "active":
            # Reloading a stopped unit fails; the file is in place for its next start.
            return {
                "skipped": f"{svc.unit} is not running; change takes effect on start"
            }
        output = self._systemctl(svc, mode)
        return {"output": output, "status": self._wait_active(svc)}

    def _recover(self, svc: ServiceConfig) -> dict[str, Any]:
        """After restoring the old file, bring the service back on it."""
        try:
            self._systemctl(svc, "restart")
            return {"ok": True, "status": self._wait_active(svc)}
        except HelperError as exc:
            log.error("recovery restart of %s failed: %s", svc.unit, exc.message)
            return {"ok": False, "error": exc.message, **exc.detail}

    @staticmethod
    def _read(path: Path) -> bytes | None:
        try:
            st = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(st.st_mode):
            raise HelperError(
                "invalid", f"{path} is not a regular file (symlinks are refused)"
            )
        return path.read_bytes()

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        parent = path.parent
        if not parent.is_dir():
            raise HelperError("failed", f"directory {parent} does not exist")
        try:
            old = path.lstat()
            mode, uid, gid = stat.S_IMODE(old.st_mode), old.st_uid, old.st_gid
        except FileNotFoundError:
            mode, uid, gid = 0o644, -1, -1
        tmp = parent / f".{path.name}.pimon-tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, data)
            os.fchmod(fd, mode)
            if uid != -1 and os.geteuid() == 0:
                os.fchown(fd, uid, gid)
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            tmp.unlink(missing_ok=True)
            raise
        os.close(fd)
        os.replace(tmp, path)
        dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def _restore(self, path: Path, old: bytes | None) -> None:
        if old is None:
            path.unlink(missing_ok=True)
        else:
            self._atomic_write(path, old)

    def _backup(self, service: str, file_id: str, data: bytes) -> Path:
        directory = self.cfg.backup_dir / service
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        dest = directory / f"{file_id}.{stamp}.conf"
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        # Timestamps sort lexically, so the oldest come first.
        old = sorted(directory.glob(f"{file_id}.*.conf"))
        for stale in old[: max(0, len(old) - self.cfg.backups_keep)]:
            stale.unlink(missing_ok=True)
        return dest

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        """Serialise state-changing requests (systemd may run several helpers)."""
        self.cfg.backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.cfg.backup_dir / ".lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
