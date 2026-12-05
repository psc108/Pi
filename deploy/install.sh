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

usage() {
    cat <<EOF
Usage: sudo $(basename "$0") --role agent|hub [--allow-from ADDR] [--no-firewall]
                              [--enable-control] [--wheelhouse DIR] [--dry-run]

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
            --dry-run) DRY_RUN=1; shift ;;
            -h|--help) usage; exit 0 ;;
            *) log "unknown argument: $1"; usage; exit 64 ;;
        esac
    done
    if [[ "${ROLE}" != "agent" && "${ROLE}" != "hub" ]]; then
        log "--role must be 'agent' or 'hub'"
        usage
        exit 64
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
    if [[ -n "${WHEELHOUSE}" ]]; then
        # Offline: every package comes from the wheelhouse. Force-reinstall so a
        # rebuilt wheel with an unchanged version number still replaces the old one.
        run "${PREFIX}/venv/bin/pip" install --quiet --no-index \
            --find-links "${WHEELHOUSE}" --force-reinstall "pimon[${ROLE}]"
    else
        run "${PREFIX}/venv/bin/pip" install --quiet --upgrade pip
        run "${PREFIX}/venv/bin/pip" install --quiet --upgrade "${SRC_DIR}[${ROLE}]"
    fi
}

write_secret_file() {
    local path="$1"
    if [[ -f "${path}" ]]; then
        log "keeping existing ${path}"
        return
    fi
    log "generating ${path}"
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
    fi
    if [[ "${ROLE}" == "agent" ]]; then
        write_secret_file "${CONF_DIR}/agent.token"
    else
        run install -d -m 750 -o root -g "${SERVICE_USER}" "${CONF_DIR}/tokens"
    fi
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
    run systemctl daemon-reload
    run systemctl enable --now pimon-helper.socket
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
    if [[ "${ROLE}" == "agent" ]]; then
        log "Next: copy ${CONF_DIR}/agent.token to the hub as ${CONF_DIR}/tokens/$(hostname).token"
        log "and add this node to the hub's ${CONF_DIR}/hub.yaml (url: http://$(hostname -I 2>/dev/null | awk '{print $1}'):$(configured_port 9101))."
        if [[ "${ENABLE_CONTROL}" -eq 1 ]]; then
            log "Service control: copy ${CONF_DIR}/agent-admin.token to the hub as"
            log "  ${CONF_DIR}/tokens/$(hostname).admin.token, set admin_token_file on the node"
            log "  in hub.yaml, and make sure hub.yaml has 'auth' (control is off without it)."
        fi
    else
        log "Next: edit ${CONF_DIR}/hub.yaml (nodes, auth), then: systemctl restart pimon-hub"
    fi
}

main "$@"
