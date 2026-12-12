#!/usr/bin/env bash
# Install or upgrade the pimon agent or hub on this host (Raspberry Pi OS / Debian /
# Ubuntu). Run as root from a checkout of the repository. Idempotent: re-running
# upgrades the package and leaves existing config and tokens untouched.
set -euo pipefail

PREFIX="/opt/pimon"
CONF_DIR="/etc/pimon"
SERVICE_USER="pimon"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ROLE=""
DRY_RUN=0
WHEELHOUSE=""
ALLOW_FROM=""
FIREWALL=1
ENABLE_CONTROL=0
WITH_KISMET=0
WITH_ROUTER=0
JOIN_URL=""
JOIN_CODE=""
JOIN_NAME=""
CA_FINGERPRINT=""
# Files this run created: the first-install setup hints are shown only for these.
CREATED=()

usage() {
    cat <<EOF
Usage: sudo $(basename "$0") --role agent|hub [--allow-from ADDR] [--no-firewall]
                              [--enable-control] [--wheelhouse DIR] [--dry-run]
       sudo $(basename "$0") --join HUB-URL --code CODE [--name NAME] [...]

  --role agent       install the metrics agent (run on every Pi)
  --role hub         install the central dashboard (one host)
  --allow-from ADDR  source address or CIDR allowed through ufw:
                       agent: the hub's IP (port 9101 opened to it only;
                              without it no agent rule is added)
                       hub:   who may open the dashboard (default: this
                              host's LAN subnet, e.g. 192.168.1.0/24)
  --no-firewall      do not touch ufw
  --enable-control   agent only: install the root helper (pimon-helper.socket)
                     and an admin token so the hub can manage the services in
                     /etc/pimon/helper.yaml (e.g. unbound)
  --with-kismet      also install Kismet from the kismetwireless.net apt repo
                     for the Kismet card (implies --enable-control)
  --with-router      also install the router (BT/EE Smart Hub) deps and enable
                     the Router card on this node (implies --enable-control)
  --join HUB-URL     add this Pi to a hub, e.g. --join http://192.168.1.182:8080
  --code CODE        the join code from the dashboard (Cluster > Add Pis);
                     implies --role agent --enable-control and opens the
                     agent port to the hub only
  --name NAME        node name on the hub (default: this host's name)
  --ca-fingerprint SHA256
                     with an https --join URL: fetch the cluster's root CA
                     from http://<hub>/ca.crt, check it has this SHA-256
                     fingerprint, and trust it (the dashboard's join command
                     includes it when you use the front door)
  --wheelhouse DIR   offline install: take all Python packages from DIR
                     (built with deploy/build-wheelhouse.sh), never from PyPI
  --dry-run          print the actions without changing anything
  -h, --help         show this help

ufw rules are only added when ufw is installed and active; the installer never
enables ufw itself. A hub polling an agent on the same host goes over loopback
and needs no agent rule.
EOF
}

log() { printf '[pimon-install] %s\n' "$*" >&2; }

run() {
    log "+ $*"
    if [[ "${DRY_RUN}" -eq 0 ]]; then
        "$@"
    fi
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --role) ROLE="${2:-}"; shift 2 ;;
            --wheelhouse) WHEELHOUSE="${2:-}"; shift 2 ;;
            --allow-from) ALLOW_FROM="${2:-}"; shift 2 ;;
            --no-firewall) FIREWALL=0; shift ;;
            --enable-control) ENABLE_CONTROL=1; shift ;;
            --with-kismet) WITH_KISMET=1; shift ;;
            --with-router) WITH_ROUTER=1; shift ;;
            --join) JOIN_URL="${2:-}"; shift 2 ;;
            --code) JOIN_CODE="${2:-}"; shift 2 ;;
            --name) JOIN_NAME="${2:-}"; shift 2 ;;
            --ca-fingerprint) CA_FINGERPRINT="${2:-}"; shift 2 ;;
            --dry-run) DRY_RUN=1; shift ;;
            -h|--help) usage; exit 0 ;;
            *) log "unknown argument: $1"; usage; exit 64 ;;
        esac
    done
    if [[ -n "${JOIN_URL}${JOIN_CODE}" ]]; then
        join_defaults
    fi
    if [[ "${ROLE}" != "agent" && "${ROLE}" != "hub" ]]; then
        log "--role must be 'agent' or 'hub'"
        usage
        exit 64
    fi
    if [[ "${WITH_KISMET}" -eq 1 || "${WITH_ROUTER}" -eq 1 ]]; then
        ENABLE_CONTROL=1
    fi
    if [[ "${ENABLE_CONTROL}" -eq 1 && "${ROLE}" != "agent" ]]; then
        log "--enable-control applies to --role agent only"
        exit 64
    fi
    if [[ -n "${WHEELHOUSE}" ]]; then
        if [[ ! -d "${WHEELHOUSE}" ]] || ! compgen -G "${WHEELHOUSE}/pimon-*.whl" >/dev/null; then
            log "--wheelhouse ${WHEELHOUSE}: no pimon-*.whl found (build it with deploy/build-wheelhouse.sh)"
            exit 66
        fi
        WHEELHOUSE="$(cd "${WHEELHOUSE}" && pwd)"
    fi
    if [[ -n "${ALLOW_FROM}" ]]; then
        if ! python3 -c 'import ipaddress, sys; ipaddress.ip_network(sys.argv[1], strict=False)' \
            "${ALLOW_FROM}" 2>/dev/null; then
            log "--allow-from ${ALLOW_FROM}: not an IP address or CIDR"
            exit 64
        fi
        if [[ "${ALLOW_FROM}" == "0.0.0.0/0" || "${ALLOW_FROM}" == "::/0" ]]; then
            log "--allow-from ${ALLOW_FROM}: refusing to open pimon to every address"
            exit 64
        fi
    fi
}

preflight() {
    if [[ "${DRY_RUN}" -eq 0 && "${EUID}" -ne 0 ]]; then
        log "must run as root (or use --dry-run)"
        exit 77
    fi
    if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
        log "python3 >= 3.11 required (Raspberry Pi OS Bookworm or later)"
        exit 69
    fi
    if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
        if [[ -n "${WHEELHOUSE}" ]]; then
            log "python3-venv is missing and this is an offline install;"
            log "install it from .deb files first (see docs/install-agent-ethernet.md)"
            exit 69
        fi
        run apt-get update -y
        run apt-get install -y --no-install-recommends python3-venv
    fi
}

ensure_user() {
    if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
        run useradd --system --home-dir /nonexistent --no-create-home \
            --shell /usr/sbin/nologin "${SERVICE_USER}"
    fi
    if [[ "${ROLE}" == "agent" ]] && getent group video >/dev/null; then
        run usermod -aG video "${SERVICE_USER}"
    fi
}

install_package() {
    if [[ ! -x "${PREFIX}/venv/bin/python" ]]; then
        run python3 -m venv "${PREFIX}/venv"
    fi
    # Router support (USP to a BT/EE Smart Hub) is an extra, installed only when
    # asked, so the common agent stays lean.
    local extras="${ROLE}"
    [[ "${WITH_ROUTER}" -eq 1 ]] && extras="${extras},router"
    if [[ -n "${WHEELHOUSE}" ]]; then
        # Offline: every package comes from the wheelhouse. Force-reinstall so a
        # rebuilt wheel with an unchanged version number still replaces the old one.
        run "${PREFIX}/venv/bin/pip" install --quiet --no-index \
            --find-links "${WHEELHOUSE}" --force-reinstall "pimon[${extras}]"
    else
        run "${PREFIX}/venv/bin/pip" install --quiet --upgrade pip
        run "${PREFIX}/venv/bin/pip" install --quiet --upgrade "${SRC_DIR}[${extras}]"
    fi
}

write_secret_file() {
    local path="$1"
    if [[ -f "${path}" ]]; then
        log "keeping existing ${path}"
        return
    fi
    log "generating ${path}"
    CREATED+=("${path}")
    if [[ "${DRY_RUN}" -eq 0 ]]; then
        (umask 027 && python3 -c 'import secrets; print(secrets.token_hex(32))' >"${path}")
        chown "root:${SERVICE_USER}" "${path}"
        chmod 640 "${path}"
    fi
}

install_config() {
    run install -d -m 750 -o root -g "${SERVICE_USER}" "${CONF_DIR}"
    local cfg="${CONF_DIR}/${ROLE}.yaml"
    if [[ -f "${cfg}" ]]; then
        log "keeping existing ${cfg}"
    else
        run install -m 640 -o root -g "${SERVICE_USER}" \
            "${SCRIPT_DIR}/config/${ROLE}.yaml.example" "${cfg}"
        CREATED+=("${cfg}")
    fi
    if [[ "${ROLE}" == "agent" ]]; then
        write_secret_file "${CONF_DIR}/agent.token"
    else
        run install -d -m 750 -o root -g "${SERVICE_USER}" "${CONF_DIR}/tokens"
    fi
}

created_this_run() {
    local f
    for f in "${CREATED[@]}"; do
        [[ "${f}" == "$1" ]] && return 0
    done
    return 1
}

# Addresses that mean "this host" in a hub.yaml node url.
is_local_host() {
    local host="$1" addr
    case "${host}" in
        localhost | 127.0.0.1 | ::1 | "$(hostname)" | "$(hostname -f 2>/dev/null || true)") return 0 ;;
    esac
    for addr in $(hostname -I 2>/dev/null || true); do
        [[ "${host}" == "${addr}" ]] && return 0
    done
    return 1
}

# The local hub's entry for this host, if a hub runs here and lists it:
# name, token_file, admin_token_file, has_auth separated by \x1f (not a tab:
# read would merge consecutive tabs and shift empty fields).
local_hub_entry() {
    local hub_cfg="${CONF_DIR}/hub.yaml" py="${PREFIX}/venv/bin/python" name host rest
    [[ -r "${hub_cfg}" && -x "${py}" ]] || return 1
    while IFS=$'\x1f' read -r name host rest; do
        if is_local_host "${host}"; then
            printf '%s\x1f%s\n' "${name}" "${rest}"
            return 0
        fi
    done < <("${py}" - "${hub_cfg}" 2>/dev/null <<'PYEOF'
import sys
from urllib.parse import urlsplit

import yaml

cfg = yaml.safe_load(open(sys.argv[1])) or {}
auth = "yes" if cfg.get("auth") else ""
for node in cfg.get("nodes") or []:
    host = urlsplit(str(node.get("url", ""))).hostname or ""
    fields = [node.get("name", ""), host, node.get("token_file", ""),
              node.get("admin_token_file", ""), auth]
    print("\x1f".join(str(f or "") for f in fields))
PYEOF
)
    return 1
}

# Does ufw already have an allow rule for this TCP port (from anywhere)?
ufw_allows_port() {
    [[ "${EUID}" -eq 0 ]] || return 1
    ufw status 2>/dev/null | grep -qE "^${1}/tcp[[:space:]]+ALLOW"
}

# Port the service will actually bind: from the installed config if it sets one.
configured_port() {
    local cfg="${CONF_DIR}/${ROLE}.yaml" default_port="$1" port=""
    if [[ -r "${cfg}" ]]; then
        port="$(awk '/^listen_port:/ {print $2; exit}' "${cfg}")"
    fi
    if [[ "${port}" =~ ^[0-9]+$ ]]; then
        printf '%s\n' "${port}"
    else
        printf '%s\n' "${default_port}"
    fi
}

# Subnet of the interface carrying the default route, e.g. 192.168.1.0/24.
lan_subnet() {
    local dev
    dev="$(ip -o -4 route show default 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')"
    [[ -n "${dev}" ]] || return 1
    ip -o -4 route show dev "${dev}" proto kernel scope link 2>/dev/null | awk '{print $1; exit}'
}

# Open the service port in ufw. ufw default-denies inbound on the fleet Pis, so
# without this the hub and agents silently drop connections. ufw itself skips
# rules that already exist, which keeps re-runs idempotent.
configure_firewall() {
    if [[ "${FIREWALL}" -eq 0 ]]; then
        log "--no-firewall: leaving ufw untouched"
        return
    fi
    if ! command -v ufw >/dev/null 2>&1; then
        log "ufw not installed: no firewall rule added"
        return
    fi
    if [[ "${EUID}" -ne 0 ]]; then
        log "not root (dry run): cannot read ufw status, showing the rule ufw would get"
    elif ! ufw status 2>/dev/null | grep -q '^Status: active'; then
        log "ufw is inactive: no firewall rule added (the installer never enables ufw)"
        return
    fi

    local port src comment
    if [[ "${ROLE}" == "hub" ]]; then
        port="$(configured_port 8080)"
        src="${ALLOW_FROM:-$(lan_subnet || true)}"
        if [[ -z "${src}" ]]; then
            log "could not work out the LAN subnet; re-run with --allow-from CIDR to open ${port}/tcp"
            return
        fi
        comment="pimon hub dashboard"
    else
        port="$(configured_port 9101)"
        src="${ALLOW_FROM}"
        if [[ -z "${src}" ]] && local_hub_entry >/dev/null; then
            log "ufw: ${port}/tcp stays closed; the hub on this host reaches the agent locally"
            return
        fi
        if [[ -z "${src}" ]] && ufw_allows_port "${port}"; then
            log "ufw: keeping the existing rule for ${port}/tcp"
            return
        fi
        if [[ -z "${src}" ]]; then
            log "WARNING: ufw is active and no --allow-from given: ${port}/tcp stays closed."
            log "  The hub cannot reach this agent unless it runs on this host. Re-run with"
            log "  --allow-from <hub-ip>, or: ufw allow from <hub-ip> to any port ${port} proto tcp"
            return
        fi
        comment="pimon agent (hub only)"
    fi
    run ufw allow from "${src}" to any port "${port}" proto tcp comment "${comment}"
}

# Let the dashboard deploy updates from this checkout: git runs as the
# checkout's owner, install.sh as root. Added once; never rewritten.
add_deploy_config() {
    local helper_cfg="$1" owner branch
    if [[ -f "${helper_cfg}" ]] && grep -qE '^deploy:' "${helper_cfg}"; then
        log "keeping deploy settings already in ${helper_cfg}"
        return
    fi
    if [[ ! -d "${SRC_DIR}/.git" ]]; then
        log "${SRC_DIR} is not a git checkout: dashboard deploys not configured"
        return
    fi
    owner="$(stat -c %U "${SRC_DIR}")"
    if [[ "${EUID}" -eq 0 ]]; then
        branch="$(runuser -u "${owner}" -- git -C "${SRC_DIR}" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    else
        branch="$(git -C "${SRC_DIR}" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    fi
    [[ -n "${branch}" && "${branch}" != "HEAD" ]] || branch="main"
    log "enabling dashboard deploys from ${SRC_DIR} (git as ${owner}, branch ${branch})"
    if [[ "${DRY_RUN}" -eq 0 ]]; then
        printf '\n# Added by install.sh --enable-control: dashboard deploys from this checkout\ndeploy:\n  repo: %s\n  user: %s\n  remote: origin\n  branch: %s\n' \
            "${SRC_DIR}" "${owner}" "${branch}" >>"${helper_cfg}"
    fi
}

# Kismet card: install Kismet from its own apt repo (the distro's is older),
# and put the agent's service user in the kismet group so captures it starts
# need no extra privilege. Never fails the whole install if the repo is down.
install_kismet() {
    [[ "${WITH_KISMET}" -eq 1 ]] || return 0
    if command -v kismet >/dev/null 2>&1; then
        log "kismet: already installed ($(kismet --version 2>/dev/null | head -1))"
    else
        log "kismet: adding the kismetwireless.net apt repo and installing"
        if [[ "${DRY_RUN}" -eq 0 ]]; then
            local codename arch keyring
            codename="$(. /etc/os-release && echo "${VERSION_CODENAME:-}")"
            arch="$(dpkg --print-architecture 2>/dev/null || true)"
            if [[ -z "${codename}" ]]; then
                log "kismet: cannot read the OS codename; skipping (install kismet by hand)"
                return 0
            fi
            # The Kismet Debian repo builds only amd64 and arm64.
            if [[ "${arch}" != "amd64" && "${arch}" != "arm64" ]]; then
                log "kismet: no Kismet apt build for '${arch}' (amd64/arm64 only);"
                log "  use a 64-bit OS on the Pi, or build Kismet from source. Skipping."
                return 0
            fi
            # Kismet's documented keyring path; refresh it in case its signing
            # key changed (Kismet rotated keys in 2026).
            keyring=/usr/share/keyrings/kismet-archive-keyring.gpg
            rm -f "${keyring}"
            if curl -fsSL --proto '=https' https://www.kismetwireless.net/repos/kismet-release.gpg.key \
                | gpg --dearmor -o "${keyring}" 2>/dev/null; then
                chmod 0644 "${keyring}"
                printf 'deb [signed-by=%s] https://www.kismetwireless.net/repos/apt/release/%s %s main\n' \
                    "${keyring}" "${codename}" "${codename}" >/etc/apt/sources.list.d/kismet.list
                if ! apt-get update -y; then
                    log "kismet: apt-get update failed (repo for '${codename}'?); install by hand"
                    return 0
                fi
                # Non-interactive: don't prompt about suid helper capture perms.
                echo "kismet-core kismet-core/install-setuid boolean true" | debconf-set-selections || true
                if ! DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends kismet; then
                    log "kismet: apt install failed; install it by hand, then use the card"
                    return 0
                fi
            else
                log "kismet: could not fetch the repo signing key; install kismet by hand"
                return 0
            fi
        fi
    fi
    # The capture user (the kismet helper runs it as 'kismet' if that user
    # exists; kismet's package creates the kismet group).
    if getent group kismet >/dev/null 2>&1 && [[ "${DRY_RUN}" -eq 0 ]]; then
        run usermod -aG kismet "${SERVICE_USER}" || true
    fi
}

# Wi-Fi card: the boot/replug/timer reconciler for virtual interfaces and
# monitor mode. It does nothing until the dashboard saves Wi-Fi settings.
install_wifi() {
    local unit
    for unit in pimon-wifi.service pimon-wifi.timer; do
        run install -m 644 "${SCRIPT_DIR}/systemd/${unit}" "/etc/systemd/system/${unit}"
    done
    run install -m 644 "${SCRIPT_DIR}/udev/90-pimon-wifi.rules" /etc/udev/rules.d/90-pimon-wifi.rules
    if command -v udevadm >/dev/null 2>&1; then
        run udevadm control --reload
    fi
    if ! command -v iw >/dev/null 2>&1; then
        log "note: 'iw' is not installed; the Wi-Fi card needs it (apt-get install -y --no-install-recommends iw)"
    fi
}

# Service control: a socket-activated root helper the agent talks to over
# /run/pimon/helper.sock, plus a separate admin token. Never overwrites an
# existing helper.yaml or token.
install_control() {
    [[ "${ENABLE_CONTROL}" -eq 1 ]] || return 0
    write_secret_file "${CONF_DIR}/agent-admin.token"
    local helper_cfg="${CONF_DIR}/helper.yaml" agent_cfg="${CONF_DIR}/agent.yaml"
    if [[ -f "${helper_cfg}" ]]; then
        log "keeping existing ${helper_cfg}"
    else
        # root-owned: the agent (group pimon) may read it but never change it.
        run install -m 644 -o root -g root "${SCRIPT_DIR}/config/helper.yaml.example" "${helper_cfg}"
    fi
    add_deploy_config "${helper_cfg}"
    # Turn the Router card on in helper.yaml (idempotent: only if not present).
    if [[ "${WITH_ROUTER}" -eq 1 ]] && ! grep -qE '^router:' "${helper_cfg}"; then
        log "enabling the router card in ${helper_cfg}"
        if [[ "${DRY_RUN}" -eq 0 ]]; then
            printf '\n# Added by install.sh --with-router\nrouter:\n  enabled: true\n' \
                >>"${helper_cfg}"
        fi
    fi
    if [[ -f "${agent_cfg}" ]] && grep -qE '^admin_token_file:' "${agent_cfg}"; then
        log "keeping admin_token_file already set in ${agent_cfg}"
    else
        log "enabling the control API in ${agent_cfg}"
        if [[ "${DRY_RUN}" -eq 0 ]]; then
            printf '\n# Added by install.sh --enable-control\nadmin_token_file: %s\n' \
                "${CONF_DIR}/agent-admin.token" >>"${agent_cfg}"
        fi
    fi
    local unit
    for unit in pimon-helper.socket pimon-helper@.service; do
        run install -m 644 "${SCRIPT_DIR}/systemd/${unit}" "/etc/systemd/system/${unit}"
    done
    install_wifi
    install_kismet
    run systemctl daemon-reload
    run systemctl enable --now pimon-helper.socket
    run systemctl enable pimon-wifi.service pimon-wifi.timer
    run systemctl start pimon-wifi.timer
    if ! command -v unbound-checkconf >/dev/null 2>&1; then
        log "note: unbound is not installed here; remove it from ${helper_cfg} or install it"
    fi
}

install_service() {
    local unit="pimon-${ROLE}.service"
    run install -m 644 "${SCRIPT_DIR}/systemd/${unit}" "/etc/systemd/system/${unit}"
    run systemctl daemon-reload
    run systemctl enable "${unit}"
    run systemctl restart "${unit}"
}

main() {
    parse_args "$@"
    preflight
    ensure_user
    install_package
    install_config
    configure_firewall
    install_control
    install_service
    log "pimon-${ROLE} installed."
    if [[ -n "${JOIN_URL}" ]]; then
        join_hub
    else
        setup_hints
    fi
}

# --join/--code: validate, and default the rest (agent with service control,
# agent port open to the hub's address only).
join_defaults() {
    if [[ -z "${JOIN_URL}" || -z "${JOIN_CODE}" ]]; then
        log "--join and --code go together"
        exit 64
    fi
    if [[ ! "${JOIN_URL}" =~ ^https?://[^/[:space:]]+/?$ ]]; then
        log "--join ${JOIN_URL}: expected the hub's address, e.g. http://192.168.1.182:8080"
        exit 64
    fi
    JOIN_URL="${JOIN_URL%/}"
    if [[ ! "${JOIN_CODE}" =~ ^pmj-[A-Za-z0-9_-]{8,60}$ ]]; then
        log "--code: not a join code (they start with pmj-); copy it from the dashboard"
        exit 64
    fi
    if [[ -n "${CA_FINGERPRINT}" ]]; then
        CA_FINGERPRINT="$(tr -d ':' <<<"${CA_FINGERPRINT}" | tr 'A-F' 'a-f')"
        if [[ ! "${CA_FINGERPRINT}" =~ ^[0-9a-f]{64}$ ]]; then
            log "--ca-fingerprint: expected a SHA-256 fingerprint (64 hex digits)"
            exit 64
        fi
        if [[ "${JOIN_URL}" != https://* ]]; then
            log "--ca-fingerprint goes with an https:// --join URL"
            exit 64
        fi
    fi
    JOIN_NAME="${JOIN_NAME:-$(hostname)}"
    if [[ ! "${JOIN_NAME}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$ ]]; then
        log "--name ${JOIN_NAME}: 1-63 chars of letters, digits, '.', '_' or '-'"
        exit 64
    fi
    if [[ -n "${ROLE}" && "${ROLE}" != "agent" ]]; then
        log "--join installs the agent; drop --role ${ROLE}"
        exit 64
    fi
    ROLE="agent"
    ENABLE_CONTROL=1
    if [[ -z "${ALLOW_FROM}" ]]; then
        local hub_host hub_ip
        hub_host="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.urlsplit(sys.argv[1]).hostname or "")' "${JOIN_URL}")"
        if ! is_local_host "${hub_host}"; then
            hub_ip="$(python3 -c 'import socket, sys; print(socket.getaddrinfo(sys.argv[1], None)[0][4][0])' "${hub_host}" 2>/dev/null || true)"
            if [[ -z "${hub_ip}" ]]; then
                log "--join: cannot resolve ${hub_host}"
                exit 68
            fi
            ALLOW_FROM="${hub_ip}"
        fi
    fi
}

# Fetch the cluster's root CA over plain http and keep it only if its SHA-256
# matches the fingerprint from the dashboard: the fingerprint, copied from a
# signed-in page, is what makes the download trustworthy.
fetch_cluster_ca() {  # url fingerprint dest
    python3 - "$1" "$2" "$3" <<'PYCA'
import hashlib, ssl, sys, urllib.request
url, want, dest = sys.argv[1:4]
try:
    with urllib.request.urlopen(url, timeout=15) as resp:
        pem = resp.read(65536).decode("ascii")
    der = ssl.PEM_cert_to_DER_cert(pem)
except (OSError, ValueError, UnicodeDecodeError) as exc:
    print(f"[pimon-install] cannot fetch the cluster CA from {url}: {exc}", file=sys.stderr)
    sys.exit(1)
got = hashlib.sha256(der).hexdigest()
if got != want:
    print(f"[pimon-install] the CA at {url} has fingerprint {got}, not {want}: "
          "refusing it (wrong hub, or someone in the way)", file=sys.stderr)
    sys.exit(1)
with open(dest, "w") as fh:
    fh.write(ssl.DER_cert_to_PEM_cert(der))
PYCA
}

trust_cluster_ca() {
    local host dest tmp
    host="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.urlsplit(sys.argv[1]).hostname)' "${JOIN_URL}")"
    dest="/usr/local/share/ca-certificates/pimon-cluster-${host}.crt"
    log "checking the cluster CA at http://${host}/ca.crt against the fingerprint"
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        return
    fi
    tmp="$(mktemp)"
    if ! fetch_cluster_ca "http://${host}/ca.crt" "${CA_FINGERPRINT}" "${tmp}"; then
        rm -f "${tmp}"
        exit 1
    fi
    install -D -m 644 "${tmp}" "${dest}"
    rm -f "${tmp}"
    update-ca-certificates >/dev/null
    JOIN_CAFILE="${dest}"
    log "trusting the cluster CA (${dest})"
}

# Register this Pi with the hub: send the join code and this agent's tokens.
# The hub accepts only after reaching the agent back with them.
join_hub() {
    local port scheme host=""
    port="$(configured_port 9101)"
    scheme="http"
    if grep -qE '^tls_certfile:' "${CONF_DIR}/agent.yaml" 2>/dev/null; then
        scheme="https"
        host="$(hostname -f 2>/dev/null || hostname)"
    fi
    if [[ -n "${CA_FINGERPRINT}" ]]; then
        trust_cluster_ca
    fi
    log "joining ${JOIN_URL} as '${JOIN_NAME}' (agent ${scheme}, port ${port})"
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        log "(dry run: not contacting the hub)"
        return
    fi
    # Tokens are read from their files by python, never put on a command line.
    JOIN_URL="${JOIN_URL}" JOIN_CODE="${JOIN_CODE}" JOIN_NAME="${JOIN_NAME}" \
        AGENT_PORT="${port}" AGENT_SCHEME="${scheme}" AGENT_HOST="${host}" \
        JOIN_CAFILE="${JOIN_CAFILE:-}" CONF_DIR="${CONF_DIR}" python3 - <<'PYJOIN'
import json, os, socket, ssl, sys, time, urllib.error, urllib.request
from pathlib import Path

env = os.environ
conf = Path(env["CONF_DIR"])
port = int(env["AGENT_PORT"])

def say(msg):
    print(f"[pimon-install] {msg}", file=sys.stderr)

# The hub connects back straight away: wait for the agent to listen.
for _ in range(60):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        break
    except OSError:
        time.sleep(0.5)
else:
    say(f"the agent is not listening on port {port}; see: journalctl -u pimon-agent")
    sys.exit(1)

body = {
    "code": env["JOIN_CODE"],
    "name": env["JOIN_NAME"],
    "port": port,
    "scheme": env["AGENT_SCHEME"],
    "token": (conf / "agent.token").read_text().strip(),
}
admin = conf / "agent-admin.token"
if admin.exists():
    body["admin_token"] = admin.read_text().strip()
if env.get("AGENT_HOST"):
    body["host"] = env["AGENT_HOST"]
req = urllib.request.Request(
    env["JOIN_URL"] + "/api/join",
    data=json.dumps(body).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
try:
    ctx = ssl.create_default_context(cafile=env.get("JOIN_CAFILE") or None)
    with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
        out = json.load(resp)
except urllib.error.HTTPError as exc:
    try:
        detail = json.load(exc).get("detail")
    except ValueError:
        detail = None
    say(f"the hub refused the join (HTTP {exc.code}): {detail or exc.reason}")
    sys.exit(1)
except (urllib.error.URLError, OSError) as exc:
    say(f"cannot reach the hub at {env['JOIN_URL']}: {exc}")
    sys.exit(1)
verb = "re-joined" if out.get("rejoined") else "joined"
group = f" in group '{out['group']}'" if out.get("group") else " (no group yet)"
say(f"{verb} the hub as '{out['name']}'{group}; it polls {out['url']}")
if not out.get("control"):
    say("note: the hub cannot manage services here (no admin token sent)")
PYJOIN
}

# What is left to do by hand. A first install gets the full checklist; a re-run
# (e.g. a dashboard deploy) only mentions steps that are verifiably missing,
# which it can check when the hub runs on this host.
setup_hints() {
    if [[ "${ROLE}" == "hub" ]]; then
        if created_this_run "${CONF_DIR}/hub.yaml"; then
            log "Next: edit ${CONF_DIR}/hub.yaml (nodes, auth), then: systemctl restart pimon-hub"
        fi
        return
    fi
    local entry name token_file admin_file has_auth
    if entry="$(local_hub_entry)"; then
        IFS=$'\x1f' read -r name token_file admin_file has_auth <<<"${entry}"
        if [[ -z "${token_file}" || ! -f "${token_file}" ]]; then
            log "Next: copy ${CONF_DIR}/agent.token to ${token_file:-the token_file} for node '${name}' in ${CONF_DIR}/hub.yaml"
        fi
        if [[ "${ENABLE_CONTROL}" -eq 1 ]]; then
            if [[ -z "${admin_file}" ]]; then
                log "Service control: set admin_token_file for node '${name}' in ${CONF_DIR}/hub.yaml"
                log "  (copy ${CONF_DIR}/agent-admin.token to ${CONF_DIR}/tokens/${name}.admin.token)"
            elif [[ ! -f "${admin_file}" ]]; then
                log "Service control: copy ${CONF_DIR}/agent-admin.token to ${admin_file}"
            fi
            if [[ -z "${has_auth}" ]]; then
                log "Service control is off until ${CONF_DIR}/hub.yaml has an 'auth' section"
            fi
        fi
        return
    fi
    if created_this_run "${CONF_DIR}/agent.token"; then
        log "Next: copy ${CONF_DIR}/agent.token to the hub as ${CONF_DIR}/tokens/$(hostname).token"
        log "and add this node to the hub's ${CONF_DIR}/hub.yaml (url: http://$(hostname -I 2>/dev/null | awk '{print $1}'):$(configured_port 9101))."
    fi
    if [[ "${ENABLE_CONTROL}" -eq 1 ]] && created_this_run "${CONF_DIR}/agent-admin.token"; then
        log "Service control: copy ${CONF_DIR}/agent-admin.token to the hub as"
        log "  ${CONF_DIR}/tokens/$(hostname).admin.token, set admin_token_file on the node"
        log "  in hub.yaml, and make sure hub.yaml has 'auth' (control is off without it)."
    fi
}

# Sourcing (for tests) defines the functions without running anything.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
