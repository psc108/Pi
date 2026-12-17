"""Self-update: fetch pimon from git and re-run install.sh.

Two halves:

* `Deployer` is used by the helper to report status, check for updates and
  start a deploy. It returns quickly.
* `python -m pimon.helper.deploy --target SHA` is the deploy job itself. The
  helper launches it as a transient systemd unit (`pimon-deploy.service`) so it
  survives install.sh restarting pimon-agent and pimon-hub, which are the very
  processes that asked for it.

git always runs as the checkout's owner (via `systemd-run --uid`), so root
never writes into the user's working copy; only install.sh runs as root. The
helper's sandbox hides /home, which systemd-run also sidesteps cleanly.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import pwd
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pimon.helper.config import DEFAULT_CONFIG_PATH, DeployConfig, HelperConfig
from pimon.helper.protocol import HelperError

log = logging.getLogger("pimon.helper.deploy")

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]
UNIT = "pimon-deploy.service"
CONF_DIR = Path("/etc/pimon")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_COMMITS = 50
MAX_FILES = 200
LOG_TAIL_BYTES = 24_000
_SEP = "\x1f"


def _now() -> float:
    return time.time()


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def default_install_steps(conf_dir: Path = CONF_DIR) -> list[list[str]]:
    """Re-run install.sh for whatever roles this node already has."""
    steps: list[list[str]] = []
    if (conf_dir / "agent.yaml").exists():
        # Deploy needs the control API, so an agent here always has it.
        steps.append(["--role", "agent", "--enable-control"])
    if (conf_dir / "hub.yaml").exists():
        steps.append(["--role", "hub"])
    return steps


class Deployer:
    def __init__(
        self,
        cfg: DeployConfig,
        runner: Runner,
        config_path: Path = DEFAULT_CONFIG_PATH,
        as_user: bool = True,
        conf_dir: Path = CONF_DIR,
    ) -> None:
        self.cfg = cfg
        self._run_cmd = runner
        self.config_path = config_path
        self.as_user = as_user
        self.conf_dir = conf_dir

    # ------------------------------------------------------------ plumbing

    @property
    def state_file(self) -> Path:
        return self.cfg.state_dir / "state.json"

    @property
    def check_file(self) -> Path:
        return self.cfg.state_dir / "check.json"

    @property
    def log_file(self) -> Path:
        return self.cfg.state_dir / "deploy.log"

    @property
    def tracking(self) -> str:
        return f"{self.cfg.remote}/{self.cfg.branch}"

    def _run(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._run_cmd(cmd, timeout)
        except FileNotFoundError as exc:
            raise HelperError("failed", f"command not found: {cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise HelperError("timeout", f"{cmd[0]} timed out") from exc

    def git_cmd(self, *args: str) -> list[str]:
        base = ["git", "-C", str(self.cfg.repo), *args]
        if not self.as_user:
            return base
        try:
            home = pwd.getpwnam(self.cfg.user).pw_dir
        except KeyError as exc:
            raise HelperError(
                "failed", f"deploy user {self.cfg.user!r} does not exist"
            ) from exc
        return [
            "systemd-run",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            f"--uid={self.cfg.user}",
            f"--working-directory={self.cfg.repo}",
            f"--setenv=HOME={home}",
            "--setenv=GIT_TERMINAL_PROMPT=0",
            "--setenv=LANG=C.UTF-8",
            "--",
            *base,
        ]

    def git(self, *args: str, timeout: float = 30.0, check: bool = True) -> str:
        proc = self._run(self.git_cmd(*args), timeout)
        if check and proc.returncode != 0:
            raise HelperError(
                "failed",
                f"git {args[0]} failed",
                {"output": (proc.stderr or proc.stdout or "").strip()[-4000:]},
            )
        return proc.stdout

    def _commit(self, ref: str) -> dict[str, Any]:
        out = self.git("log", "-1", f"--format=%H{_SEP}%s{_SEP}%an{_SEP}%ct", ref)
        sha, subject, author, ts = (out.strip().split(_SEP) + ["", "", "", "0"])[:4]
        return {
            "sha": sha,
            "subject": subject,
            "author": author,
            "date": float(ts or 0),
        }

    def _dirty(self) -> list[str]:
        out = self.git("status", "--porcelain", "--untracked-files=no")
        return [line[3:] for line in out.splitlines() if line.strip()][:MAX_FILES]

    def running(self) -> bool:
        proc = self._run(["systemctl", "is-active", UNIT], 10.0)
        return proc.stdout.strip() in ("active", "activating", "reloading")

    # ------------------------------------------------------------ helper ops

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "configured": True,
            "repo": str(self.cfg.repo),
            "user": self.cfg.user,
            "remote": self.cfg.remote,
            "branch": self.cfg.branch,
            "install": self.cfg.install or default_install_steps(self.conf_dir),
            "running": self.running(),
            "job": _read_json(self.state_file),
            "last_check": _read_json(self.check_file),
        }
        try:
            out["head"] = self._commit("HEAD")
            out["dirty"] = self._dirty()
        except HelperError as exc:
            out["head"] = None
            out["dirty"] = []
            out["repo_error"] = f"{exc.message}: {exc.detail.get('output', '')}".strip(
                ": "
            )
        out["log"] = self._log_tail()
        return out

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

    def check(self) -> dict[str, Any]:
        self.git("fetch", "--quiet", self.cfg.remote, self.cfg.branch, timeout=120.0)
        head = self._commit("HEAD")
        remote = self._commit(self.tracking)
        counts = self.git(
            "rev-list", "--left-right", "--count", f"HEAD...{self.tracking}"
        )
        ahead, behind = (int(x) for x in counts.split())
        commits = []
        for line in self.git(
            "log",
            f"--max-count={MAX_COMMITS}",
            f"--format=%H{_SEP}%s{_SEP}%an{_SEP}%ct",
            f"HEAD..{self.tracking}",
        ).splitlines():
            sha, subject, author, ts = (line.split(_SEP) + ["", "", "", "0"])[:4]
            commits.append(
                {
                    "sha": sha,
                    "subject": subject,
                    "author": author,
                    "date": float(ts or 0),
                }
            )
        files = []
        for line in self.git(
            "diff", "--name-status", "HEAD", self.tracking
        ).splitlines()[:MAX_FILES]:
            status, _, path = line.partition("\t")
            files.append({"status": status, "path": path.replace("\t", " → ")})
        dirty = self._dirty()

        blocked = None
        if dirty:
            blocked = f"{self.cfg.repo} has uncommitted changes to tracked files"
        elif ahead:
            blocked = (
                f"{self.cfg.repo} has {ahead} local commit(s) not on {self.tracking}"
            )
        elif not behind:
            blocked = "already up to date"
        result = {
            "checked_at": _now(),
            "head": head,
            "remote": remote,
            "ahead": ahead,
            "behind": behind,
            "commits": commits,
            "files": files,
            "dirty": dirty,
            "can_deploy": blocked is None,
            "blocked_reason": blocked,
        }
        _write_json(self.check_file, result)
        return result

    def start(self, target: Any) -> dict[str, Any]:
        if not isinstance(target, str) or not SHA_RE.match(target):
            raise HelperError(
                "invalid", "target must be a full 40-character commit sha"
            )
        if self.running():
            raise HelperError("conflict", "a deploy is already running")
        stress = self._run(["systemctl", "is-active", "pimon-stress.service"], 10.0)
        if stress.stdout.strip() in ("active", "activating"):
            raise HelperError("conflict", "a stress test is running; stop it first")
        catalogue = self._run(
            ["systemctl", "is-active", "pimon-catalogue.service"], 10.0
        )
        if catalogue.stdout.strip() in ("active", "activating"):
            raise HelperError(
                "conflict", "a catalogue install or removal is running; wait for it"
            )
        job = {
            "id": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
            "target": target,
            "status": "starting",
            "step": "launching",
            "started": _now(),
        }
        _write_json(self.state_file, job)
        cmd = [
            "systemd-run",
            f"--unit={UNIT}",
            "--collect",
            "--quiet",
            "--description=pimon deploy",
            "--property=RuntimeMaxSec=1800",
            "--",
            sys.executable,
            "-m",
            "pimon.helper.deploy",
            "--config",
            str(self.config_path),
            "--target",
            target,
        ]
        proc = self._run(cmd, 30.0)
        if proc.returncode != 0:
            job.update(
                status="failed", error="could not start the deploy job", finished=_now()
            )
            _write_json(self.state_file, job)
            raise HelperError(
                "failed",
                "could not start the deploy job",
                {"output": (proc.stderr or proc.stdout).strip()},
            )
        log.info("deploy of %s started (%s)", target[:12], UNIT)
        return job

    # ------------------------------------------------------------ the job

    def run_job(self, target: str) -> int:
        """Runs inside pimon-deploy.service as root. Returns an exit code."""
        job = _read_json(self.state_file) or {
            "id": "manual",
            "target": target,
            "started": _now(),
        }
        job.update(target=target, status="running", error=None)
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.log_file.open("w") as logfh:

            def say(msg: str) -> None:
                logfh.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
                logfh.flush()

            def step(name: str) -> None:
                job["step"] = name
                _write_json(self.state_file, job)
                say(f"== {name}")

            try:
                step("fetch")
                self.git(
                    "fetch", "--quiet", self.cfg.remote, self.cfg.branch, timeout=120.0
                )
                job["from"] = self._commit("HEAD")["sha"]
                say(f"current {job['from'][:12]}, target {target[:12]}")

                step("verify")
                if self._dirty():
                    raise HelperError(
                        "failed",
                        f"{self.cfg.repo} has uncommitted changes; "
                        "commit or stash them",
                    )
                is_published = (
                    self._run(
                        self.git_cmd(
                            "merge-base", "--is-ancestor", target, self.tracking
                        ),
                        30.0,
                    ).returncode
                    == 0
                )
                if not is_published:
                    raise HelperError(
                        "failed", f"{target[:12]} is not on {self.tracking}"
                    )

                step("update checkout")
                if job["from"] != target:
                    say(
                        self.git("merge", "--ff-only", target, timeout=60.0).strip()
                        or "fast-forwarded"
                    )
                head = self._commit("HEAD")["sha"]
                if head != target:
                    raise HelperError(
                        "failed",
                        f"checkout is at {head[:12]}, not {target[:12]} "
                        "(local commits, or the target is older than the checkout)",
                    )

                steps = self.cfg.install or default_install_steps(self.conf_dir)
                if not steps:
                    raise HelperError(
                        "failed", "nothing to install: no agent.yaml or hub.yaml found"
                    )
                for args in steps:
                    step(f"install.sh {' '.join(args)}")
                    rc = self._install(args, logfh)
                    if rc != 0:
                        raise HelperError(
                            "failed", f"install.sh {' '.join(args)} exited {rc}"
                        )

                job.update(status="success", step="done", finished=_now())
                _write_json(self.state_file, job)
                say(f"deployed {target[:12]}")
                return 0
            except HelperError as exc:
                detail = exc.detail.get("output")
                if detail:
                    say(detail)
                say(f"FAILED: {exc.message}")
                job.update(status="failed", error=exc.message, finished=_now())
                _write_json(self.state_file, job)
                return 1
            except Exception as exc:  # noqa: BLE001 - always record the outcome
                say(f"FAILED: unexpected error: {exc!r}")
                job.update(
                    status="failed", error=f"unexpected error: {exc}", finished=_now()
                )
                _write_json(self.state_file, job)
                return 1

    def _install(self, args: list[str], logfh: Any) -> int:
        script = self.cfg.repo / "deploy" / "install.sh"
        proc = subprocess.run(
            ["bash", str(script), *args],
            stdout=logfh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=self.cfg.repo,
            timeout=1200,
            check=False,
        )
        return proc.returncode


def main(argv: list[str] | None = None) -> int:
    from pimon.helper.ops import run_command

    parser = argparse.ArgumentParser(
        prog="pimon-deploy", description="pimon deploy job"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--target", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    cfg = HelperConfig.load(args.config)
    if cfg.deploy is None:
        log.error("no deploy section in %s", args.config)
        return 2
    if not SHA_RE.match(args.target):
        log.error("target must be a 40-character sha")
        return 2
    with contextlib.suppress(KeyboardInterrupt):
        return Deployer(cfg.deploy, run_command, args.config).run_job(args.target)
    return 1


if __name__ == "__main__":
    sys.exit(main())
