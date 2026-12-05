"""install.sh only nags about setup steps that are actually missing."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

INSTALL_SH = Path(__file__).resolve().parents[1] / "deploy" / "install.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

HUB_YAML = """\
auth:
  username: admin
  password_hash: x
nodes:
  - name: pi-dns
    url: http://127.0.0.1:9101
    token_file: {tokens}/pi-dns.token
    admin_token_file: {tokens}/pi-dns.admin.token
  - name: far-away
    url: http://203.0.113.9:9101
    token_file: {tokens}/far-away.token
"""


def _hints(
    tmp_path: Path, role: str, *, control: bool = True, created: tuple[str, ...] = ()
) -> list[str]:
    prefix = tmp_path / "opt"
    (prefix / "venv" / "bin").mkdir(parents=True, exist_ok=True)
    py = prefix / "venv" / "bin" / "python"
    if not py.exists():
        # A wrapper, not a symlink: a symlinked venv python loses its packages.
        py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        py.chmod(0o755)
    conf = tmp_path / "etc"
    created_list = " ".join(f'"{conf}/{c}"' for c in created)
    script = f"""
source "{INSTALL_SH}"
CONF_DIR="{conf}"; PREFIX="{prefix}"; ROLE={role}
ENABLE_CONTROL={1 if control else 0}; CREATED=({created_list})
setup_hints
"""
    proc = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True
    )
    return [line.removeprefix("[pimon-install] ") for line in proc.stderr.splitlines()]


@pytest.fixture
def conf(tmp_path: Path) -> Path:
    conf = tmp_path / "etc"
    (conf / "tokens").mkdir(parents=True)
    return conf


def test_rerun_with_complete_local_hub_is_quiet(tmp_path: Path, conf: Path) -> None:
    (conf / "hub.yaml").write_text(HUB_YAML.format(tokens=conf / "tokens"))
    (conf / "tokens" / "pi-dns.token").write_text("t")
    (conf / "tokens" / "pi-dns.admin.token").write_text("a")
    assert _hints(tmp_path, "agent") == []
    assert _hints(tmp_path, "hub") == []


def test_rerun_with_local_hub_reports_only_missing_steps(
    tmp_path: Path, conf: Path
) -> None:
    hub = HUB_YAML.format(tokens=conf / "tokens")
    hub = hub.replace("auth:\n  username: admin\n  password_hash: x\n", "")
    hub = hub.replace(f"    admin_token_file: {conf}/tokens/pi-dns.admin.token\n", "")
    (conf / "hub.yaml").write_text(hub)
    (conf / "tokens" / "pi-dns.token").write_text("t")
    out = _hints(tmp_path, "agent")
    assert any("set admin_token_file for node 'pi-dns'" in line for line in out)
    assert any("'auth' section" in line for line in out)
    assert not any("agent.token" in line and "copy" in line for line in out)
    (conf / "tokens" / "pi-dns.token").unlink()
    assert any(
        f"to {conf}/tokens/pi-dns.token" in line for line in _hints(tmp_path, "agent")
    )


def test_rerun_without_local_hub_is_quiet(tmp_path: Path, conf: Path) -> None:
    assert _hints(tmp_path, "agent") == []


def test_first_install_prints_checklist(tmp_path: Path, conf: Path) -> None:
    out = _hints(
        tmp_path, "agent", created=("agent.token", "agent-admin.token", "agent.yaml")
    )
    assert any(line.startswith("Next: copy") for line in out)
    assert any(line.startswith("Service control: copy") for line in out)
    hub = _hints(tmp_path, "hub", created=("hub.yaml",))
    assert hub == [
        f"Next: edit {conf}/hub.yaml (nodes, auth), then: systemctl restart pimon-hub"
    ]


def test_local_hub_entry_ignores_remote_nodes(tmp_path: Path, conf: Path) -> None:
    hub = HUB_YAML.format(tokens=conf / "tokens").replace("127.0.0.1", "198.51.100.7")
    (conf / "hub.yaml").write_text(hub)
    assert _hints(tmp_path, "agent") == []  # no local entry, nothing created
