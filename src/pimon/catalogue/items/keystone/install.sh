#!/usr/bin/env bash
# Keystone in a virtual environment, served by gunicorn. Safe to run again.
set -euo pipefail

readonly ROOT=/opt/keystone
readonly VENV="${ROOT}/venv"
readonly ETC=/etc/keystone
readonly UNITS=/etc/systemd/system

die() { echo "ERROR: $*" >&2; exit 1; }
configure() { "${VENV}/bin/python" "${ITEM_DIR}/configure.py" "$@"; }
as_keystone() { runuser -u keystone -- "$@"; }

# This Pi's entry in the member list, or else the address it uses to reach MySQL.
own_address() {
    local ip
    for ip in ${OPT_MEMBERS//,/ }; do
        if ip -4 -o addr show | grep -qF " ${ip}/"; then
            echo "${ip}"
            return
        fi
    done
    [[ -z "${OPT_MEMBERS}" ]] || return 0
    ip -4 -o route get "${OPT_DB_HOSTS%%,*}" | sed -n 's/.* src \([0-9.]*\).*/\1/p' \
        | grep -v '^127\.' || hostname -I | tr ' ' '\n' | grep -m1 -E '^[0-9.]+$' || true
}

check_request() {
    case "$(dpkg --print-architecture)" in
        arm64 | amd64) ;;
        *) die "Keystone needs 64-bit Raspberry Pi OS" ;;
    esac
    if [[ -n "${OPT_MEMBERS}" || -n "${OPT_SHARED_ADDRESS}" ]]; then
        [[ "${OPT_MEMBERS}" == *,* ]] || die "Keystone Pis needs at least two addresses"
        [[ -n "${OPT_SHARED_ADDRESS}" ]] || die "fill in Shared address as well as Keystone Pis"
        [[ ",${OPT_MEMBERS}," != *",${OPT_SHARED_ADDRESS},"* ]] \
            || die "Shared address must be an unused one, not one of the Keystone Pis"
        [[ -n "${SELF}" ]] || die "none of the Keystone Pis (${OPT_MEMBERS}) is this Pi's address"
    fi
    [[ -n "${SELF}" ]] || die "this Pi has no IPv4 address"
}

install_software() {
    id keystone >/dev/null 2>&1 \
        || useradd --system --user-group --no-create-home --home-dir "${ROOT}" \
            --shell /usr/sbin/nologin keystone
    install -d -m 0755 "${ROOT}"
    install -d -m 0750 -o root -g keystone "${ETC}"
    # An OS upgrade can take away the Python the environment was made with.
    if ! "${VENV}/bin/python" -m pip --version >/dev/null 2>&1; then
        python3 -m venv --clear "${VENV}"
    fi
    echo "installing Keystone and its Python packages"
    PIP_CONFIG_FILE=/dev/null "${VENV}/bin/python" -m pip install --quiet --no-input \
        --disable-pip-version-check --no-cache-dir --only-binary :all: \
        -r "${ITEM_DIR}/requirements.txt"
}

# Python's MySQL driver can't fail over between the Pis of a MySQL cluster, so a
# local proxy sends Keystone to the first one that answers.
setup_db_proxy() {
    local ip role="" n=0
    {
        cat <<CFG
# Written by pimon (catalogue item: keystone).
global
    maxconn 500
defaults
    mode tcp
    timeout connect 5s
    timeout client 2h
    timeout server 2h
listen mysql
    bind 127.0.0.1:3307
    default-server check inter 2s fall 2 rise 2 on-marked-down shutdown-sessions
CFG
        for ip in ${OPT_DB_HOSTS//,/ }; do
            n=$(( n + 1 ))
            echo "    server mysql${n} ${ip}:3306${role}"
            role=" backup"
        done
    } >"${ETC}/db-proxy.cfg"
    chown root:keystone "${ETC}/db-proxy.cfg"
    chmod 0640 "${ETC}/db-proxy.cfg"
    cat >"${UNITS}/keystone-db-proxy.service" <<UNIT
[Unit]
Description=Keystone's route to MySQL (pimon catalogue)
Wants=network-online.target
After=network-online.target

[Service]
Type=notify
User=keystone
ExecStart=/usr/sbin/haproxy -Ws -f ${ETC}/db-proxy.cfg
Restart=always
RestartSec=2
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable --quiet keystone-db-proxy.service
    systemctl restart keystone-db-proxy.service
}

setup_service() {
    # In a file, because Keystone tries to read gunicorn's command line as its own.
    cat >"${ETC}/gunicorn.conf.py" <<CFG
# Written by pimon (catalogue item: keystone).
wsgi_app = "keystone.wsgi.api:application"
bind = "0.0.0.0:5000"
workers = 3
timeout = 60
control_socket_disable = True
CFG
    chmod 0644 "${ETC}/gunicorn.conf.py"
    cat >"${UNITS}/keystone.service" <<UNIT
[Unit]
Description=OpenStack Keystone (pimon catalogue)
Wants=network-online.target keystone-db-proxy.service
After=network-online.target keystone-db-proxy.service mariadb.service

[Service]
Type=notify
User=keystone
Environment=GUNICORN_CMD_ARGS=--config=${ETC}/gunicorn.conf.py
ExecStart=${VENV}/bin/gunicorn
Restart=always
RestartSec=3
KillMode=mixed
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable --quiet keystone.service
    systemctl restart keystone.service
}

# Signs in through the API, so the whole path to the database is covered.
check_service() {
    local i
    for (( i = 0; i < 30; i++ )); do
        "${ROOT}/check" && break
        sleep 2
    done
    if ! "${ROOT}/check"; then
        journalctl -u keystone.service -n 40 --no-pager || true
        die "Keystone is not answering on port 5000"
    fi
    [[ -n "${OPT_ADMIN_PASSWORD}" ]] || return 0
    "${VENV}/bin/python" - <<'PY' || die "Keystone is up but signing in as admin failed"
import json, os, urllib.request
domain = {"id": "default"}
user = {"name": "admin", "domain": domain, "password": os.environ["OPT_ADMIN_PASSWORD"]}
body = {"auth": {
    "identity": {"methods": ["password"], "password": {"user": user}},
    "scope": {"project": {"name": "admin", "domain": domain}},
}}
urllib.request.urlopen(urllib.request.Request(
    "http://127.0.0.1:5000/v3/auth/tokens", json.dumps(body).encode(),
    {"Content-Type": "application/json"}), timeout=60)
print("signed in as admin")
PY
}

write_check() {
    cat >"${ROOT}/check" <<'CHECK'
#!/usr/bin/env bash
# Is Keystone on this Pi answering? (also decides who holds the shared address)
exec 2>/dev/null 3<>/dev/tcp/127.0.0.1/5000 || exit 1
printf 'GET /v3 HTTP/1.0\r\nHost: localhost\r\n\r\n' >&3
read -r -t 5 _ status _ <&3 && [[ "${status}" == 200 ]]
CHECK
    chmod 0755 "${ROOT}/check"
}

setup_shared_address() {
    local interface prefix ip priority=150 mine=0
    local -a peers=()
    if [[ -z "${OPT_SHARED_ADDRESS}" ]]; then
        systemctl disable --quiet --now keystone-address.service 2>/dev/null || true
        rm -f "${UNITS}/keystone-address.service" "${ETC}/keepalived.conf"
        systemctl daemon-reload
        return
    fi
    read -r interface prefix <<<"${PLACED}"
    # The first in the list holds the address while it is healthy.
    for ip in ${OPT_MEMBERS//,/ }; do
        if [[ "${ip}" == "${SELF}" ]]; then mine="${priority}"; else peers+=("${ip}"); fi
        priority=$(( priority - 10 ))
    done
    cat >"${ETC}/keepalived.conf" <<CFG
# Written by pimon (catalogue item: keystone).
global_defs {
    enable_script_security
    script_user root
}
vrrp_script keystone {
    script "${ROOT}/check"
    interval 3
    timeout 6
    fall 2
    rise 2
}
vrrp_instance keystone {
    state BACKUP
    interface ${interface}
    virtual_router_id $(( ${OPT_SHARED_ADDRESS##*.} % 255 + 1 ))
    priority ${mine}
    advert_int 1
    unicast_src_ip ${SELF}
    unicast_peer {$(printf '\n        %s' "${peers[@]}")
    }
    virtual_ipaddress {
        ${OPT_SHARED_ADDRESS}/${prefix} dev ${interface}
    }
    track_script {
        keystone
    }
}
CFG
    chmod 0644 "${ETC}/keepalived.conf"
    cat >"${UNITS}/keystone-address.service" <<UNIT
[Unit]
Description=Keystone's shared address (pimon catalogue)
Wants=network-online.target
After=network-online.target keystone.service

[Service]
ExecStart=/usr/sbin/keepalived --dont-fork --log-console --use-file ${ETC}/keepalived.conf --pid /run/keystone-address.pid --vrrp_pid /run/keystone-address-vrrp.pid
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
    systemctl daemon-reload
    systemctl enable --quiet keystone-address.service
    systemctl restart keystone-address.service
    sleep 2
    systemctl is-active --quiet keystone-address.service \
        || { journalctl -u keystone-address.service -n 20 --no-pager; die "the shared address service did not start"; }
}

SELF="$(own_address)"
check_request
install_software
# Before anything in the shared database changes: a bad address must not reach
# the Keystone Pis already running.
PLACED=""
if [[ -n "${OPT_SHARED_ADDRESS}" ]]; then
    PLACED="$(configure interface "${SELF}" "${OPT_SHARED_ADDRESS}")"
fi
write_check
setup_db_proxy
configure prepare
echo "updating the database tables"
as_keystone "${VENV}/bin/keystone-manage" db_sync
url="http://${OPT_SHARED_ADDRESS:-${SELF}}:5000/v3"
configure endpoints "${url}"
setup_service
check_service
setup_shared_address
echo "Keystone is at ${url} (region ${OPT_REGION}, user admin, project admin, domain Default)"
