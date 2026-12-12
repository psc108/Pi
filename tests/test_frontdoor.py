"""deploy/frontdoor.sh in --stage mode: the CA, certificate and config it writes."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "frontdoor.sh"
PASS = "test-passphrase-123"

pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")


def _run(stage: Path, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
    # A new session has no terminal, so the script reads answers from stdin.
    return subprocess.run(
        [str(SCRIPT), "--stage", str(stage), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
        start_new_session=True,
        check=False,
    )


def _openssl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["openssl", *args], capture_output=True, text=True, check=False
    )


@pytest.fixture
def staged(tmp_path: Path) -> Path:
    (tmp_path / "etc" / "pimon").mkdir(parents=True)
    (tmp_path / "etc/pimon/hub.yaml").write_text("nodes: []\n")
    r = _run(tmp_path, stdin=f"{PASS}\n{PASS}\n")
    assert r.returncode == 0, r.stderr
    return tmp_path


def test_ca_and_certificate(staged: Path) -> None:
    ca = staged / "etc/pimon/ca"
    leaf = staged / "etc/pimon/tls/pimon.pi.home.arpa/cert.pem"
    ok = _openssl("verify", "-CAfile", str(ca / "root.crt"), "-untrusted",
                  str(ca / "intermediate.crt"), str(leaf))  # fmt: skip
    assert ok.returncode == 0, ok.stdout + ok.stderr
    text = _openssl("x509", "-in", str(ca / "root.crt"), "-noout", "-text").stdout
    assert "Name Constraints: critical" in text and "DNS:pi.home.arpa" in text
    assert "384 bit" in text
    assert "ENCRYPTED PRIVATE KEY" in (ca / "root.key").read_text()
    san = _openssl("x509", "-in", str(leaf), "-noout", "-ext", "subjectAltName")
    assert "DNS:pimon.pi.home.arpa, DNS:auth.pi.home.arpa" in san.stdout
    for key in (ca / "root.key", ca / "intermediate.key", leaf.parent / "key.pem"):
        assert key.stat().st_mode & 0o077 == 0, key
    assert (staged / "etc/pimon/proxy.secret").stat().st_mode & 0o007 == 0


def test_nginx_and_hub_config(staged: Path) -> None:
    site = (staged / "etc/nginx/sites-available/pimon-frontdoor.conf").read_text()
    join = site.split("location = /api/join {", 1)[1].split("}", 1)[0]
    assert "auth_request" not in join and "pimon-proxy-secret.conf" in join
    api = site.split("location /api/ {", 1)[1].split("}", 1)[0]
    assert "auth_request /internal/authelia/authz" in api and "error_page" not in api
    up = site.split("location = /api/images/upload {", 1)[1].split("}", 1)[0]
    assert "auth_request /internal/authelia/authz" in up
    assert "client_max_body_size 0;" in up and "proxy_request_buffering off;" in up
    assert 'proxy_set_header Authorization "";' in site
    secret = (staged / "etc/pimon/proxy.secret").read_text().strip()
    assert secret in (staged / "etc/nginx/pimon-proxy-secret.conf").read_text()
    assert secret not in site
    assert "alias /usr/local/share/pimon/pi.home.arpa-root-ca.crt;" in site
    assert (staged / "usr/local/share/pimon/pi.home.arpa-root-ca.crt").exists()
    hub = (staged / "etc/pimon/hub.yaml").read_text()
    assert "proxy_auth:\n  secret_file: /etc/pimon/proxy.secret" in hub
    assert "ca_file: /etc/pimon/pi.home.arpa-root-ca.crt" in hub
    cfg = (staged / "etc/authelia/configuration.yml").read_text()
    assert "policy: two_factor" in cfg and "domain: 'pi.home.arpa'" in cfg


def test_rerun_keeps_everything(staged: Path) -> None:
    ca = staged / "etc/pimon/ca/root.crt"
    before = {p: p.read_bytes() for p in (
        ca, staged / "etc/pimon/tls/pimon.pi.home.arpa/cert.pem",
        staged / "etc/pimon/proxy.secret", staged / "etc/authelia/secrets/session",
    )}  # fmt: skip
    r = _run(staged)  # no passphrase needed: nothing new to sign
    assert r.returncode == 0, r.stderr
    assert all(p.read_bytes() == b for p, b in before.items())
    assert (staged / "etc/pimon/hub.yaml").read_text().count("proxy_auth:") == 1


def test_names_must_be_under_the_domain(tmp_path: Path) -> None:
    r = _run(tmp_path, "--app-host", "pimon.example.com")
    assert r.returncode == 1 and "must be a lower-case name under" in r.stderr


def test_access_by_ip_is_sent_to_the_dashboard_name(staged: Path) -> None:
    """By IP, Authelia's portal fails ("issue retrieving the current user
    state"): a default server redirects anything unnamed to the app host."""
    site = (staged / "etc/nginx/sites-available/pimon-frontdoor.conf").read_text()
    default = site.split("listen 443 ssl default_server;", 1)[1]
    assert "return 301 https://pimon.pi.home.arpa/;" in default
    assert site.count("default_server;") == 4


def test_no_second_default_server(tmp_path: Path) -> None:
    enabled = tmp_path / "etc/nginx/sites-enabled"
    enabled.mkdir(parents=True)
    (enabled / "mysite").write_text("server { listen 80 default_server; }\n")
    (tmp_path / "etc/pimon").mkdir(parents=True)
    r = _run(tmp_path, stdin=f"{PASS}\n{PASS}\n")
    assert r.returncode == 0, r.stderr
    site = (tmp_path / "etc/nginx/sites-available/pimon-frontdoor.conf").read_text()
    assert "default_server" not in site
    assert "another site is the default server" in r.stderr


def test_kismet_proxy_behind_authelia(staged: Path) -> None:
    site = (staged / "etc/nginx/sites-available/pimon-frontdoor.conf").read_text()
    km = site.split("location /kismet/ {", 1)[1].split("    }", 1)[0]
    assert "auth_request /internal/authelia/authz" in km
    assert "proxy_pass http://127.0.0.1:2501" in km
    # WebSocket upgrade (Kismet's event bus) and iframe framing on our origin.
    assert "proxy_set_header Connection $pimon_connection_upgrade" in km
    assert "proxy_set_header Upgrade $http_upgrade" in km
    # Kismet's UI reads these to build its URLs under the /kismet/ prefix;
    # without them the UI emits root-relative paths that 404 against the hub.
    assert "proxy_set_header X-Proxy-Dir kismet/" in km
    assert "proxy_set_header X-Scheme $scheme" in km
    assert "proxy_set_header Host $http_host" in km
    assert "proxy_hide_header X-Frame-Options" in km
    assert "frame-ancestors https://pimon.pi.home.arpa" in km
    assert "map $http_upgrade $pimon_connection_upgrade {" in site
    cfg = (staged / "etc/authelia/configuration.yml").read_text()
    # Admins-only rule for /kismet comes before the catch-all app rule.
    kismet_rule = cfg.index("^/kismet")
    assert "group:admins" in cfg[kismet_rule : kismet_rule + 120]


def test_kismet_can_point_elsewhere(tmp_path: Path) -> None:
    (tmp_path / "etc" / "pimon").mkdir(parents=True)
    (tmp_path / "etc/pimon/hub.yaml").write_text("nodes: []\n")
    r = _run(tmp_path, "--kismet", "10.0.0.5:2501", "--kismet-group", "wifiadmins",
             stdin=f"{PASS}\n{PASS}\n")  # fmt: skip
    assert r.returncode == 0, r.stderr
    site = (tmp_path / "etc/nginx/sites-available/pimon-frontdoor.conf").read_text()
    assert "proxy_pass http://10.0.0.5:2501" in site
    cfg = (tmp_path / "etc/authelia/configuration.yml").read_text()
    assert "group:wifiadmins" in cfg
