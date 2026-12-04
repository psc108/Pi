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

usage() {
    cat <<EOF
Usage: sudo $(basename "$0") --role agent|hub [--wheelhouse DIR] [--dry-run]

  --role agent       install the metrics agent (run on every Pi)
  --role hub         install the central dashboard (one host)
  --wheelhouse DIR   offline install: take all Python packages from DIR
                     (built with deploy/build-wheelhouse.sh), never from PyPI
  --dry-run          print the actions without changing anything
  -h, --help         show this help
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
    if [[ -n "${WHEELHOUSE}" ]]; then
        if [[ ! -d "${WHEELHOUSE}" ]] || ! compgen -G "${WHEELHOUSE}/pimon-*.whl" >/dev/null; then
            log "--wheelhouse ${WHEELHOUSE}: no pimon-*.whl found (build it with deploy/build-wheelhouse.sh)"
            exit 66
        fi
        WHEELHOUSE="$(cd "${WHEELHOUSE}" && pwd)"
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
    install_service
    log "pimon-${ROLE} installed."
    if [[ "${ROLE}" == "agent" ]]; then
        log "Next: copy ${CONF_DIR}/agent.token to the hub as ${CONF_DIR}/tokens/$(hostname).token"
        log "and add this node to the hub's ${CONF_DIR}/hub.yaml."
    else
        log "Next: edit ${CONF_DIR}/hub.yaml (nodes, auth), then: systemctl restart pimon-hub"
    fi
}

main "$@"
