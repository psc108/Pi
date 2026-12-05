from __future__ import annotations

import getpass
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from pimon.helper.config import DeployConfig, HelperConfig
from pimon.helper.deploy import Deployer, default_install_steps
from pimon.helper.ops import Helper
from pimon.helper.protocol import HelperError

INSTALL_SH = """#!/usr/bin/env bash
echo "install.sh $*" >> "$(dirname "$0")/../installed.txt"
[[ "${FAIL_INSTALL:-}" == "1" ]] && exit 3
exit 0
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin",
        },
    ).stdout.strip()


class FakeSystemd:
    """Real git; fake systemctl/systemd-run."""

    def __init__(self) -> None:
        self.active = False
        self.launched: list[list[str]] = []

    def __call__(
        self, cmd: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        if cmd[0] == "git":
            return subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=False
            )
        if cmd[:2] == ["systemctl", "is-active"]:
            out = "active\n" if self.active else "inactive\n"
            return subprocess.CompletedProcess(cmd, 0 if self.active else 3, out, "")
        if cmd[0] == "systemd-run":
            self.launched.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected command {cmd}")


@pytest.fixture
def env(tmp_path: Path) -> dict:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    node = tmp_path / "node"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", str(origin), str(seed))
    (seed / "deploy").mkdir()
    (seed / "deploy" / "install.sh").write_text(INSTALL_SH)
    (seed / "app.txt").write_text("v1\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "v1")
    _git(seed, "push", "origin", "HEAD:main")
    _git(tmp_path, "clone", str(origin), str(node))
    (seed / "app.txt").write_text("v2\n")
    _git(seed, "commit", "-am", "Add v2 feature")
    _git(seed, "push", "origin", "HEAD:main")

    conf = tmp_path / "etc"
    conf.mkdir()
    (conf / "agent.yaml").write_text("")
    (conf / "hub.yaml").write_text("")
    cfg = DeployConfig(repo=node, user=getpass.getuser(), state_dir=tmp_path / "state")
    fake = FakeSystemd()
    deployer = Deployer(cfg, fake, as_user=False, conf_dir=conf)
    return {
        "deployer": deployer,
        "fake": fake,
        "node": node,
        "seed": seed,
        "v2": _git(seed, "rev-parse", "HEAD"),
        "v1": _git(node, "rev-parse", "HEAD"),
    }


def test_default_install_steps(tmp_path: Path) -> None:
    assert default_install_steps(tmp_path) == []
    (tmp_path / "hub.yaml").write_text("")
    assert default_install_steps(tmp_path) == [["--role", "hub"]]
    (tmp_path / "agent.yaml").write_text("")
    assert default_install_steps(tmp_path) == [
        ["--role", "agent", "--enable-control"],
        ["--role", "hub"],
    ]


def test_status_and_check(env: dict) -> None:
    d: Deployer = env["deployer"]
    st = d.status()
    assert st["configured"] and not st["running"]
    assert st["head"]["sha"] == env["v1"] and st["dirty"] == []
    assert st["last_check"] is None and st["job"] is None

    chk = d.check()
    assert chk["behind"] == 1 and chk["ahead"] == 0
    assert chk["can_deploy"] and chk["blocked_reason"] is None
    assert chk["remote"]["sha"] == env["v2"]
    assert [c["subject"] for c in chk["commits"]] == ["Add v2 feature"]
    assert chk["files"] == [{"status": "M", "path": "app.txt"}]
    assert d.status()["last_check"]["remote"]["sha"] == env["v2"]


def test_check_blocks_dirty_and_local_commits(env: dict) -> None:
    d: Deployer = env["deployer"]
    (env["node"] / "app.txt").write_text("hand edit\n")
    chk = d.check()
    assert not chk["can_deploy"] and "uncommitted" in chk["blocked_reason"]
    assert chk["dirty"] == ["app.txt"]
    _git(env["node"], "checkout", "app.txt")
    (env["node"] / "local.txt").write_text("x")
    _git(env["node"], "add", "local.txt")
    _git(env["node"], "commit", "-m", "local only")
    chk = d.check()
    assert chk["ahead"] == 1 and "local commit" in chk["blocked_reason"]


def test_up_to_date_is_not_deployable(env: dict) -> None:
    d: Deployer = env["deployer"]
    _git(env["node"], "pull", "--ff-only")
    chk = d.check()
    assert chk["behind"] == 0 and chk["blocked_reason"] == "already up to date"


def test_start_launches_transient_unit(env: dict) -> None:
    d: Deployer = env["deployer"]
    with pytest.raises(HelperError) as exc:
        d.start("main; rm -rf /")
    assert exc.value.code == "invalid"
    job = d.start(env["v2"])
    assert job["status"] == "starting"
    cmd = env["fake"].launched[-1]
    assert "--unit=pimon-deploy.service" in cmd
    assert cmd[-2:] == ["--target", env["v2"]]
    env["fake"].active = True
    with pytest.raises(HelperError) as exc:
        d.start(env["v2"])
    assert exc.value.code == "conflict"


def test_run_job_deploys_and_installs_roles(env: dict) -> None:
    d: Deployer = env["deployer"]
    d.start(env["v2"])
    assert d.run_job(env["v2"]) == 0
    assert _git(env["node"], "rev-parse", "HEAD") == env["v2"]
    installed = (env["node"] / "installed.txt").read_text().splitlines()
    assert installed == [
        "install.sh --role agent --enable-control",
        "install.sh --role hub",
    ]
    st = d.status()
    assert st["job"]["status"] == "success" and st["job"]["from"] == env["v1"]
    assert "deployed" in st["log"]


def test_run_job_refuses_dirty_checkout(env: dict) -> None:
    d: Deployer = env["deployer"]
    (env["node"] / "app.txt").write_text("hand edit\n")
    assert d.run_job(env["v2"]) == 1
    st = d.status()
    assert st["job"]["status"] == "failed" and "uncommitted" in st["job"]["error"]
    assert _git(env["node"], "rev-parse", "HEAD") == env["v1"]
    assert not (env["node"] / "installed.txt").exists()


def test_run_job_refuses_unpublished_target(env: dict) -> None:
    d: Deployer = env["deployer"]
    assert d.run_job("0" * 40) == 1
    assert "not on origin/main" in d.status()["job"]["error"]
    assert _git(env["node"], "rev-parse", "HEAD") == env["v1"]


def test_run_job_reports_install_failure(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    d: Deployer = env["deployer"]
    monkeypatch.setenv("FAIL_INSTALL", "1")
    assert d.run_job(env["v2"]) == 1
    job = d.status()["job"]
    assert job["status"] == "failed"
    assert job["step"] == "install.sh --role agent --enable-control"
    assert "exited 3" in job["error"]


def test_git_runs_as_checkout_owner(tmp_path: Path) -> None:
    user = getpass.getuser()
    d = Deployer(DeployConfig(repo=tmp_path, user=user), runner=None)  # type: ignore[arg-type]
    cmd = d.git_cmd("status")
    assert cmd[0] == "systemd-run" and f"--uid={user}" in cmd
    assert "--setenv=GIT_TERMINAL_PROMPT=0" in cmd
    assert cmd[cmd.index("--") + 1 :] == ["git", "-C", str(tmp_path), "status"]


def test_helper_deploy_ops_without_config() -> None:
    helper = Helper(HelperConfig(), runner=FakeSystemd())
    assert helper.handle({"op": "deploy_status"}) == {
        "ok": True,
        "result": {"configured": False},
    }
    assert helper.handle({"op": "deploy_check"})["code"] == "not_found"


def test_deploy_config_validation(tmp_path: Path) -> None:
    from pydantic import ValidationError

    ok = {"repo": str(tmp_path), "user": "scottp"}
    DeployConfig.model_validate(ok)
    for bad in (
        {**ok, "repo": "relative/path"},
        {**ok, "user": "root; rm"},
        {**ok, "branch": "main..evil"},
        {**ok, "remote": "-uorigin"},
        {**ok, "install": [[]]},
    ):
        with pytest.raises(ValidationError):
            DeployConfig.model_validate(bad)
