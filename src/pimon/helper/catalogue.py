"""Installing and removing catalogue items (pimon.catalogue) on this node.

Two halves, like the other long-running jobs:

* `CatalogueController` is used by the helper to report status and start jobs.
* `python -m pimon.helper.catalogue` is the job, launched as a transient unit
  (`pimon-catalogue.service`) because the helper itself is sandboxed and
  short-lived. Install: apt packages, install.sh, firewall, then check the
  item's units are running. Remove: remove.sh, firewall, then only the packages
  the install added.

Files in `state_dir` (0700):

* `installed.json` - what is installed, with its non-secret options, and which
  packages and firewall rules it added;
* `request.json`   - the job's input, secrets included; the job deletes it as
  soon as it has read it;
* `job.json`, `catalogue.log` - the latest job. Secret values are blanked out
  of the log.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from pimon.catalogue import ITEMS_DIR as SHIPPED_ITEMS
from pimon.catalogue import (
    Item,
    OptionError,
    check_source,
    load_items,
    revision_of,
)
from pimon.helper.config import DEFAULT_CONFIG_PATH, CatalogueConfig, HelperConfig
from pimon.helper.deploy import LOG_TAIL_BYTES, _read_json, _write_json
from pimon.helper.deploy import UNIT as DEPLOY_UNIT
from pimon.helper.imaging import UNIT as IMAGE_UNIT
from pimon.helper.kismet import INSTALL_UNIT as KISMET_INSTALL_UNIT
from pimon.helper.osupdate import (
    APT_ENV,
    APT_OPTS,
    KIWIX_UNIT,
    REBOOT_UNIT,
    STRESS_UNIT,
)
from pimon.helper.osupdate import CATALOGUE_UNIT as UNIT
from pimon.helper.osupdate import UNIT as OS_UNIT
from pimon.helper.protocol import HelperError
from pimon.helper.wtools import UNIT as WTOOLS_UNIT

log = logging.getLogger("pimon.helper.catalogue")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Between systemd-run accepting the job and the unit showing as active.
_LAUNCH_GRACE_S = 15.0
_SETTLE_S = 3.0


class JobError(Exception):
    """A step failed; the message is shown on the dashboard."""


def _now() -> float:
    return time.time()


def _write_private(path: Path, data: dict[str, Any]) -> None:
    """_write_json, but never readable by others even for a moment."""
    old = os.umask(0o077)
    try:
        _write_json(path, data)
    finally:
        os.umask(old)


class CatalogueController:
    def __init__(
        self,
        cfg: CatalogueConfig,
        runner: Runner,
        config_path: Path = DEFAULT_CONFIG_PATH,
        items_dir: Path = SHIPPED_ITEMS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._run_cmd = runner
        self.config_path = config_path
        self.items_dir = items_dir
        self._sleep = sleep

    # ------------------------------------------------------------ plumbing

    @property
    def installed_file(self) -> Path:
        return self.cfg.state_dir / "installed.json"

    @property
    def request_file(self) -> Path:
        return self.cfg.state_dir / "request.json"

    @property
    def job_file(self) -> Path:
        return self.cfg.state_dir / "job.json"

    @property
    def log_file(self) -> Path:
        return self.cfg.state_dir / "catalogue.log"

    def _run(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._run_cmd(cmd, timeout)
        except FileNotFoundError as exc:
            raise HelperError("failed", f"command not found: {cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise HelperError("timeout", f"{cmd[0]} timed out") from exc

    def _active(self, unit: str) -> bool:
        proc = self._run(["systemctl", "is-active", unit], 10.0)
        return proc.stdout.strip() in ("active", "activating", "reloading")

    def _unit_states(self, units: list[str]) -> list[dict[str, str]]:
        if not units:
            return []
        lines = self._run(["systemctl", "is-active", *units], 10.0).stdout.split()
        lines += ["unknown"] * (len(units) - len(lines))
        return [{"unit": u, "state": s} for u, s in zip(units, lines, strict=False)]

    def _packages_present(self, packages: list[str]) -> set[str]:
        if not packages:
            return set()
        fmt = "${Package} ${db:Status-Status}\n"
        # Non-zero just means some are unknown to dpkg.
        proc = self._run(["dpkg-query", "-W", f"-f={fmt}", *packages], 30.0)
        rows = (line.split() for line in proc.stdout.splitlines())
        return {r[0] for r in rows if len(r) == 2 and r[1] == "installed"}

    def _installed(self) -> dict[str, dict[str, Any]]:
        return _read_json(self.installed_file) or {}

    def kiwix_library_dir(self) -> Path | None:
        """Where the installed Kiwix item keeps its ZIM files, or None."""
        entry = self._installed().get("kiwix")
        if not entry or entry.get("state") != "installed":
            return None
        folder = (entry.get("options") or {}).get("library_dir")
        return (
            Path(folder) if isinstance(folder, str) and folder.startswith("/") else None
        )

    def _save_entry(self, item_id: str, entry: dict[str, Any] | None) -> None:
        data = self._installed()
        if entry is None:
            data.pop(item_id, None)
        else:
            data[item_id] = entry
        _write_private(self.installed_file, data)

    def _log_tail(self) -> str:
        try:
            data = self.log_file.read_bytes()
        except OSError:
            return ""
        text = data[-LOG_TAIL_BYTES:].decode("utf-8", "replace")
        return text if len(data) <= LOG_TAIL_BYTES else "…" + text.split("\n", 1)[-1]

    # ------------------------------------------------------------ helper ops

    def status(self) -> dict[str, Any]:
        # Read the unit first: a job writes its result before its unit exits.
        running = self._active(UNIT)
        job = _read_json(self.job_file)
        if job and job["status"] in ("starting", "running") and not running:
            if _now() - job["started"] < _LAUNCH_GRACE_S:
                running = True
            else:
                job.update(
                    status="failed",
                    error="the job was interrupted (timeout or restart); "
                    "installing again is safe",
                )
        items = load_items(self.items_dir)
        installed = {}
        for item_id, entry in self._installed().items():
            if entry["state"] in ("installing", "removing") and not running:
                entry = {**entry, "state": "failed"}
            units = items[item_id].units if item_id in items else []
            installed[item_id] = {**entry, "units": self._unit_states(units)}
        return {
            "configured": True,
            "available": {i.id: i.revision for i in items.values()},
            "installed": installed,
            "running": running,
            "job": job,
            "log": self._log_tail(),
        }

    def _item(self, item_id: Any, revision: Any) -> Item:
        items = load_items(self.items_dir)
        item = items.get(item_id) if isinstance(item_id, str) else None
        if item is None:
            raise HelperError(
                "not_found",
                f"this Pi's pimon has no catalogue item {item_id!r}; "
                "deploy the latest pimon to it first",
            )
        if item.revision != revision:
            raise HelperError(
                "conflict",
                f"this Pi has a different version of {item.name} than the hub; "
                "deploy the same pimon to both first",
            )
        return item

    def _check_idle(self, item: Item) -> None:
        if not self.cfg.enabled:
            raise HelperError("forbidden", "the catalogue is disabled in helper.yaml")
        # Changing Kiwix mid-download could move its library folder away.
        if item.id == "kiwix" and self._active(KIWIX_UNIT):
            raise HelperError(
                "conflict", "a ZIM download is running; wait for it or stop it first"
            )
        for unit, what in (
            (UNIT, "another catalogue job"),
            (OS_UNIT, "an OS update job"),
            (DEPLOY_UNIT, "a pimon deploy"),
            (STRESS_UNIT, "a stress test"),
            (IMAGE_UNIT, "an image write"),
            (WTOOLS_UNIT, "a wireless tools job"),
            (KISMET_INSTALL_UNIT, "a Kismet install"),
            (f"{REBOOT_UNIT}.timer", "a reboot"),
        ):
            if self._active(unit):
                raise HelperError("conflict", f"{what} is running; try again after")

    def _check_not_foreign(self, item: Item) -> None:
        """Refuse to take over software somebody set up by hand: installing
        would rewrite its config, and removing would take it away."""
        if not item.units:
            return
        for unit in item.units:
            cmd = ["systemctl", "show", unit, "--property=LoadState,FragmentPath"]
            show = dict(
                line.partition("=")[::2]
                for line in self._run(cmd, 15.0).stdout.splitlines()
            )
            # A removed package leaves its init script, which systemd turns into
            # a generated unit, or a masked unit: neither is installed software.
            path = show.get("FragmentPath", "")
            generated = path.startswith("/run/systemd/generator")
            if show.get("LoadState") == "loaded" and path and not generated:
                raise HelperError(
                    "conflict",
                    f"{unit} is already on this Pi and was not installed from the "
                    "catalogue, so it is left alone",
                )

    def install(
        self, item_id: Any, revision: Any, options: Any, allow_from: Any
    ) -> dict[str, Any]:
        item = self._item(item_id, revision)
        if not isinstance(options, dict):
            raise HelperError("invalid", "options must be an object")
        try:
            values = item.check_options(options)
            source = check_source(str(allow_from)) if allow_from else None
        except OptionError as exc:
            raise HelperError("invalid", str(exc)) from exc
        self._check_idle(item)
        if item.id not in self._installed():
            self._check_not_foreign(item)
        return self._launch("install", item, values, source)

    def remove(self, item_id: Any, revision: Any) -> dict[str, Any]:
        item = self._item(item_id, revision)
        entry = self._installed().get(item.id)
        if entry is None:
            raise HelperError("not_found", f"{item.name} is not installed here")
        self._check_idle(item)
        return self._launch("remove", item, entry.get("options") or {}, None)

    def _launch(
        self, action: str, item: Item, values: dict[str, Any], source: str | None
    ) -> dict[str, Any]:
        job = {
            "action": action,
            "item": item.id,
            "name": item.name,
            "status": "starting",
            "step": "launching",
            "started": _now(),
        }
        _write_private(
            self.request_file,
            {
                "action": action,
                "item": item.id,
                "revision": item.revision,
                "options": values,
                "allow_from": source,
            },
        )
        _write_private(self.job_file, job)
        self.log_file.unlink(missing_ok=True)
        cmd = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            f"--description=pimon catalogue: {action} {item.id}",
            f"--property=RuntimeMaxSec={item.timeout_min * 60}",
            "--",
            sys.executable,
            "-m",
            "pimon.helper.catalogue",
            "--config",
            str(self.config_path),
        ]
        try:
            proc = self._run(cmd, 30.0)
            if proc.returncode != 0:
                raise HelperError(
                    "failed",
                    f"could not start the {action}",
                    {"output": (proc.stderr or proc.stdout).strip()},
                )
        except HelperError as exc:
            self.request_file.unlink(missing_ok=True)
            job.update(status="failed", error=exc.message, finished=_now())
            _write_private(self.job_file, job)
            raise
        log.info("catalogue: %s %s started (%s)", action, item.id, UNIT)
        return job

    # ------------------------------------------------------------ the job

    def run_job(self) -> int:
        """Runs inside pimon-catalogue.service as root. Returns an exit code."""
        request = _read_json(self.request_file)
        self.request_file.unlink(missing_ok=True)
        if request is None:
            log.error("no catalogue request waiting")
            return 2
        job = _read_json(self.job_file) or {"started": _now()}
        job.update(action=request["action"], item=request["item"], status="running")
        old_umask = os.umask(0o077)
        try:
            with self.log_file.open("w") as logfh:
                return _Job(self, request, job, logfh).run(old_umask)
        finally:
            os.umask(old_umask)


class _Job:
    def __init__(
        self,
        ctl: CatalogueController,
        request: dict[str, Any],
        job: dict[str, Any],
        logfh: IO[str],
    ) -> None:
        self.ctl = ctl
        self.request = request
        self.job = job
        self.logfh = logfh
        self.secrets: list[str] = []
        self.umask = 0o022

    def run(self, umask: int) -> int:
        self.umask = umask
        action, item_id = self.request["action"], self.request["item"]
        try:
            with tempfile.TemporaryDirectory(
                prefix="work-", dir=self.ctl.cfg.state_dir
            ) as tmp:
                # Work from a copy: a pimon deploy may replace the package.
                work = Path(tmp) / item_id
                shutil.copytree(self.ctl.items_dir / item_id, work)
                if revision_of(work) != self.request["revision"]:
                    raise JobError("the item changed on disk after the request")
                item = load_items(Path(tmp))[item_id]
                self.secrets = sorted(
                    (str(self.request["options"][k]) for k in item.secret_keys()
                     if k in self.request["options"]),
                    key=len, reverse=True,
                )  # fmt: skip
                if action == "install":
                    self._install(item, work)
                else:
                    self._remove(item, work)
        except (JobError, HelperError) as exc:
            return self._fail(exc.message if isinstance(exc, HelperError) else str(exc))
        except Exception as exc:  # noqa: BLE001 - always record the outcome
            log.exception("catalogue job failed")
            return self._fail(f"unexpected error: {type(exc).__name__}: {exc}")
        self.job.update(status="success", step="done", finished=_now())
        self._save_job()
        self.say(f"{action} finished")
        return 0

    # -------- plumbing

    def _clean(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "********")
        return text

    def say(self, msg: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.logfh.write(f"[{stamp}] {self._clean(msg)}\n")
        self.logfh.flush()

    def _save_job(self) -> None:
        _write_private(self.ctl.job_file, self.job)

    def _fail(self, error: str) -> int:
        error = self._clean(error)
        item_id = self.request["item"]
        with contextlib.suppress(OSError):
            entry = self.ctl._installed().get(item_id)
            if entry is not None:
                self.ctl._save_entry(
                    item_id, {**entry, "state": "failed", "error": error}
                )
        self.say(f"FAILED: {error}")
        self.job.update(status="failed", error=error, finished=_now())
        self._save_job()
        return 1

    def step(self, name: str) -> None:
        self.job["step"] = name
        self._save_job()
        self.say(f"== {name}")

    def _exec(
        self,
        cmd: list[str],
        timeout: float,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> int:
        """Run a command, copying its output to the log as it appears."""
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            env={"PATH": _PATH, "HOME": "/root", **APT_ENV, **(env or {})},
            cwd=cwd,
            umask=self.umask,
            start_new_session=True,
        )

        def copy() -> None:
            assert proc.stdout is not None
            with contextlib.suppress(ValueError):  # log closed under a daemon
                for line in proc.stdout:
                    self.logfh.write(self._clean(line))
                    self.logfh.flush()

        # A daemon started by a script can hold the pipe open for ever, so
        # wait for the command itself, not for the end of its output.
        reader = threading.Thread(target=copy, daemon=True)
        reader.start()
        try:
            rc = proc.wait(timeout)
        except subprocess.TimeoutExpired as exc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            raise JobError(
                f"{Path(cmd[0]).name} took longer than {timeout / 60:.0f} min"
            ) from exc
        finally:
            reader.join(5)
        return rc

    def _script(self, item: Item, work: Path, name: str) -> None:
        if not (work / name).is_file():
            return
        self.step(name)
        env = {"ITEM_DIR": str(work), "ITEM_ID": item.id}
        for opt in item.options:
            value = self.request["options"].get(opt.key, "")
            if isinstance(value, bool):
                value = "true" if value else "false"
            env[f"OPT_{opt.key.upper()}"] = str(value)
        rc = self._exec(
            ["bash", str(work / name)], item.timeout_min * 60, env=env, cwd=work
        )
        if rc != 0:
            raise JobError(f"{name} exited {rc}; see the log")

    def _apt(self, name: str, *args: str, timeout: float = 1800) -> None:
        self.step(name)
        rc = self._exec(["apt-get", "-y", *APT_OPTS, *args], timeout)
        if rc != 0:
            raise JobError(f"{name} exited {rc}; see the log")

    # -------- firewall

    def _ufw_active(self) -> bool:
        try:
            proc = self.ctl._run(["ufw", "status"], 30.0)
        except HelperError:
            return False  # not installed
        return "Status: active" in proc.stdout

    @staticmethod
    def _rule(r: dict[str, Any]) -> list[str]:
        port = [] if r["port"] is None else ["port", str(r["port"])]
        return ["from", r["from"], "to", "any", *port, "proto", r["proto"]]

    def _wanted_rules(self, item: Item, peers: bool) -> list[dict[str, Any]]:
        """Rules for the ports open to other cluster members, or the rest."""
        out = []
        for p in item.ports:
            if (p.from_option is not None) != peers:
                continue
            if p.from_option is not None:
                given = str(self.request["options"].get(p.from_option) or "")
                sources = [a for a in given.split(",") if a]
            else:
                sources = [self.request["allow_from"] or ""]
            out += [{"from": s, "port": p.port, "proto": p.proto} for s in sources if s]
        return out

    def _close_ports(
        self, entry: dict[str, Any], keep: Sequence[dict[str, Any]] = ()
    ) -> None:
        for r in entry.get("firewall") or []:
            if r not in keep:
                # A rule already deleted by hand is fine.
                self._exec(["ufw", "delete", "allow", *self._rule(r)], 60)
        entry["firewall"] = [r for r in entry.get("firewall") or [] if r in keep]

    def _open_ports(
        self, item: Item, entry: dict[str, Any], rules: list[dict[str, Any]]
    ) -> None:
        for rule in rules:
            if rule in entry["firewall"]:
                continue
            cmd = ["ufw", "allow", *self._rule(rule), "comment", f"pimon {item.id}"]
            if self._exec(cmd, 60) != 0:
                what = rule["proto"] if rule["port"] is None else rule["port"]
                raise JobError(f"could not open {what} in ufw")
            entry["firewall"].append(rule)
            self.ctl._save_entry(item.id, entry)

    def _firewall_before(self, item: Item, entry: dict[str, Any]) -> None:
        """Let cluster members in first: install.sh may need to reach them, and
        they it. Everyone else waits until it is configured."""
        rules = self._wanted_rules(item, peers=True)
        if rules and self._ufw_active():
            self.step("firewall: cluster members")
            self._open_ports(item, entry, rules)

    def _firewall_after(self, item: Item, entry: dict[str, Any]) -> None:
        if not item.ports and not entry["firewall"]:
            return
        self.step("firewall")
        peers = self._wanted_rules(item, peers=True)
        rules = self._wanted_rules(item, peers=False)
        if not self._ufw_active():
            ports = ", ".join(str(p) for p in item.ports)
            self.say(f"ufw is not active here, so nothing limits {ports}")
            return
        self._close_ports(entry, keep=[*peers, *rules])
        self.ctl._save_entry(item.id, entry)
        self._open_ports(item, entry, rules)
        if not self.request["allow_from"]:
            closed = [p for p in item.ports if p.from_option is None]
            if closed:
                ports = ", ".join(str(p) for p in closed)
                self.say(
                    f"no 'Allow from' given: {ports} stay closed to other machines"
                )

    # -------- install and remove

    def _install(self, item: Item, work: Path) -> None:
        ctl = self.ctl
        missing = [
            p for p in item.packages if p not in ctl._packages_present(item.packages)
        ]
        previous = ctl._installed().get(item.id) or {}
        secret = item.secret_keys()
        # Recorded before anything changes, so a failed install can be retried
        # or removed. Packages that were here already are never ours to remove.
        entry: dict[str, Any] = {
            "state": "installing",
            "version": item.version,
            "revision": item.revision,
            "installed": previous.get("installed"),
            "options": {
                k: v for k, v in self.request["options"].items() if k not in secret
            },
            "allow_from": self.request["allow_from"],
            "packages_added": sorted({*previous.get("packages_added", []), *missing}),
            "firewall": previous.get("firewall") or [],
            "error": None,
        }
        ctl._save_entry(item.id, entry)
        if missing:
            self._apt("apt-get update", "update", timeout=600)
            self._apt("apt-get install", "install", "--no-install-recommends", *missing)
        self._firewall_before(item, entry)
        self._script(item, work, "install.sh")
        self._firewall_after(item, entry)
        if item.units:
            self.step("check services")
            ctl._sleep(_SETTLE_S)
            down = [u for u in ctl._unit_states(item.units) if u["state"] != "active"]
            for u in down:
                self._exec(
                    ["journalctl", "-u", u["unit"], "-n", "25", "--no-pager"], 30
                )
            if down:
                raise JobError(
                    "not running after the install: "
                    + ", ".join(f"{u['unit']} ({u['state']})" for u in down)
                )
        entry.update(state="installed", installed=_now())
        ctl._save_entry(item.id, entry)

    def _remove(self, item: Item, work: Path) -> None:
        ctl = self.ctl
        installed = ctl._installed()
        entry = {**installed[item.id], "state": "removing", "error": None}
        ctl._save_entry(item.id, entry)
        self._script(item, work, "remove.sh")
        if entry.get("firewall"):
            self.step("firewall")
            self._close_ports(entry)
            ctl._save_entry(item.id, entry)
        others = load_items(ctl.items_dir)
        shared = {
            p
            for other in installed
            if other != item.id and other in others
            for p in others[other].packages
        }
        ours = set(entry.get("packages_added") or [])
        if kept := sorted(ours & shared):
            self.say(f"keeping {', '.join(kept)}: used by another catalogue item")
            # Hand them over, so the last item using them removes them.
            for other in installed:
                if other == item.id or other not in others:
                    continue
                if mine := set(kept) & set(others[other].packages):
                    o = installed[other]
                    added = sorted({*(o.get("packages_added") or []), *mine})
                    ctl._save_entry(other, {**o, "packages_added": added})
                    ours -= mine
        if gone := sorted(ctl._packages_present(sorted(ours - shared))):
            self._apt("apt-get remove", "remove", *gone)
        ctl._save_entry(item.id, None)


def main(argv: list[str] | None = None) -> int:
    from pimon.helper.ops import run_command

    parser = argparse.ArgumentParser(
        prog="pimon-catalogue", description="pimon catalogue install/remove job"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    cfg = HelperConfig.load(args.config)
    if not cfg.catalogue.enabled:
        log.error("the catalogue is disabled in %s", args.config)
        return 2
    return CatalogueController(cfg.catalogue, run_command, args.config).run_job()


if __name__ == "__main__":
    sys.exit(main())
