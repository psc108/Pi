#!/usr/bin/env bash
# RabbitMQ on its own or as a cluster member. Safe to run again.
#
# Every node is named rabbit@mq-<its address, dashes for dots>, fixed at the
# first install, so cluster members can work out each other's names from the
# address list alone. Erlang finds those names in its own hosts file (inetrc),
# not /etc/hosts, which cloud-init rewrites at every boot.
set -euo pipefail

readonly ETC=/etc/rabbitmq
readonly ENV_CONF="${ETC}/rabbitmq-env.conf"
readonly CONF="${ETC}/conf.d/90-pimon.conf"
readonly INETRC="${ETC}/erl_inetrc"
# Present when the Erlang cookie came from a cluster key.
readonly KEYED="${ETC}/pimon-cluster-key"
readonly DATA=/var/lib/rabbitmq
readonly COOKIE="${DATA}/.erlang.cookie"
readonly EPMD_DROPIN=/etc/systemd/system/epmd.socket.d/pimon.conf
readonly SERVICE=rabbitmq-server.service
readonly DIST_PORT=25672

WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

die() { echo "ERROR: $*" >&2; exit 1; }
ctl() { rabbitmqctl -q "$@"; }
name_for() { echo "mq-${1//./-}"; }
address_of() { local n="${1#rabbit@mq-}"; echo "${n//-/.}"; }
member_count() { tr ',' '\n' <<<"${OPT_MEMBERS}" | grep -c .; }

# This Pi's entry in the member list, or else its main address.
own_address() {
    local ip
    for ip in ${OPT_MEMBERS//,/ }; do
        if ip -4 -o addr show | grep -qF " ${ip}/"; then
            echo "${ip}"
            return
        fi
    done
    [[ -z "${OPT_MEMBERS}" ]] || return 0
    {
        ip -4 -o route get 192.0.2.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p'
        hostname -I | tr ' ' '\n' | grep -E '^[0-9.]+$'
    } | grep -v '^127\.' | head -n1 || true
}

pinned_name() {
    [[ -f "${ENV_CONF}" ]] || return 0
    sed -n 's/^NODENAME=rabbit@//p' "${ENV_CONF}"
}

check_request() {
    local version
    version="$(dpkg-query -W -f='${Version}' rabbitmq-server)"
    version="${version#*:}"
    (( ${version%%.*} >= 4 )) \
        || die "RabbitMQ ${version} is too old: this needs Raspberry Pi OS Trixie or later"
    [[ -n "${SELF}" ]] || die "this Pi has no IPv4 address"
    [[ -z "${OPT_MEMBERS}" ]] && return
    [[ "${OPT_MEMBERS}" == *,* ]] || die "Cluster members needs at least two addresses"
    [[ "${NAME}" == "$(name_for "${SELF}")" ]] || die "this Pi's RabbitMQ is named" \
        "${NAME}, after the address it had when first installed, but a cluster member's" \
        "name must match its address (${SELF}). Give the Pi its old address back, or" \
        "remove RabbitMQ and install again, which loses its queues and users"
    if [[ -z "${OPT_CLUSTER_KEY}" && ! -f "${KEYED}" ]]; then
        die "fill in Cluster key: every Pi of the cluster needs the same one"
    fi
}

# Other nodes of the cluster this node is in, one "name running(0|1)" a line.
cluster_peers() {
    ctl cluster_status --formatter json | python3 -c '
import json, sys
s = json.load(sys.stdin)
running = set(s.get("running_nodes", []))
for n in dict.fromkeys(s.get("disk_nodes", []) + s.get("ram_nodes", [])):
    if n != sys.argv[1]:
        print(n, int(n in running))
' "rabbit@${NAME}"
}

listed() { [[ ",${OPT_MEMBERS}," == *",$(address_of "$1"),"* ]]; }

# Nodes in the cluster but not in the list: refuse while one runs, otherwise
# (with forget set) drop them, so the cluster stops waiting for them.
reconcile_peers() {
    local forget="$1" node running
    while read -r node running; do
        [[ -n "${node}" ]] || continue
        listed "${node}" && continue
        if (( running )); then
            die "${node} is in this cluster but not in Cluster members. Remove RabbitMQ" \
                "from that Pi first, or add its address to the list"
        fi
        if [[ "${forget}" == forget ]]; then
            echo "dropping ${node} from the cluster: it is not in Cluster members"
            ctl forget_cluster_node "${node}"
        fi
    done < <(cluster_peers)
}

render_env() {
    cat <<CNF
# Written by pimon (catalogue item: rabbitmq). The node name stays fixed once
# set: the data in ${DATA}/mnesia is filed under it.
NODENAME=rabbit@${NAME}
export ERL_INETRC=${INETRC}
CNF
}

render_inetrc() {
    local ip
    echo "%% Written by pimon (catalogue item: rabbitmq). Erlang's own hosts list."
    echo "{lookup, [file, native]}."
    echo "{host, {127,0,0,1}, [\"${NAME}\"]}."
    for ip in ${OPT_MEMBERS//,/ }; do
        [[ "${ip}" == "${SELF}" ]] && continue
        echo "{host, {${ip//./,}}, [\"$(name_for "${ip}")\"]}."
    done
}

render_conf() {
    cat <<CNF
# Written by pimon (catalogue item: rabbitmq). Changes here are overwritten;
# put your own settings in a file that sorts after this one.
# A quarter of the RAM, so other services fit on the same Pi.
vm_memory_high_watermark.relative = 0.25
disk_free_limit.absolute = 1GB
CNF
    [[ -n "${OPT_MEMBERS}" ]] || return 0
    # With two, neither side of a split is a majority, so pausing would stop both.
    if (( $(member_count) >= 3 )); then
        echo "cluster_partition_handling = pause_minority"
    else
        echo "cluster_partition_handling = autoheal"
    fi
}

render_cookie() {
    python3 -c '
import hashlib, os
key = os.environ["OPT_CLUSTER_KEY"].encode()
print(hashlib.scrypt(key, salt=b"pimon-rabbitmq-cookie", n=2**15, r=8, p=1,
                     maxmem=2**26, dklen=32).hex().upper(), end="")'
}

# epmd tells other nodes which port this one listens on: a cluster member's
# must answer on the network, not only on loopback.
epmd_wanted() {
    [[ -n "${OPT_MEMBERS}" ]] || return 1
    [[ -f "${EPMD_DROPIN}" ]] && return 0
    systemctl show -p Listen epmd.socket 2>/dev/null | grep -q '=127\.0\.0\.1:4369'
}

same() { [[ -f "$2" ]] && cmp -s "$1" "$2"; }

stage_files() {
    install -d -m 0755 "${ETC}/conf.d"
    render_env >"${WORK}/env"
    render_inetrc >"${WORK}/inetrc"
    render_conf >"${WORK}/conf"
    if [[ -n "${OPT_CLUSTER_KEY}" ]]; then
        render_cookie >"${WORK}/cookie"
    fi
}

needs_restart() {
    same "${WORK}/env" "${ENV_CONF}" || return 0
    same "${WORK}/conf" "${CONF}" || return 0
    if [[ -f "${WORK}/cookie" ]]; then
        same "${WORK}/cookie" "${COOKIE}" || return 0
    fi
    if epmd_wanted; then [[ -f "${EPMD_DROPIN}" ]] || return 0; fi
    return 1
}

put() {
    local src="$1" dest="$2" mode="$3" owner="${4:-root:root}" tmp
    tmp="$(mktemp "${dest}.XXXXXX")"
    cat "${src}" >"${tmp}"
    chown "${owner}" "${tmp}"
    chmod "${mode}" "${tmp}"
    mv "${tmp}" "${dest}"
}

# With the node stopped: anything read only at startup.
write_startup_files() {
    local default
    put "${WORK}/env" "${ENV_CONF}" 0644
    put "${WORK}/conf" "${CONF}" 0644
    if [[ -f "${WORK}/cookie" ]]; then
        put "${WORK}/cookie" "${COOKIE}" 0400 rabbitmq:rabbitmq
        touch "${KEYED}"
    fi
    # The package started a node under its default name: nothing in it.
    default="rabbit@$(hostname -s)"
    if [[ "${default}" != "rabbit@${NAME}" && -d "${DATA}/mnesia/${default}" ]]; then
        rm -rf "${DATA}/mnesia/${default}" "${DATA}/mnesia/${default}"[.-]*
    fi
    if epmd_wanted && [[ ! -f "${EPMD_DROPIN}" ]]; then
        echo "letting epmd answer cluster members, not only this Pi"
        install -d -m 0755 "${EPMD_DROPIN%/*}"
        printf '# Written by pimon (catalogue item: rabbitmq).\n[Socket]\nListenStream=\nListenStream=4369\n' \
            >"${EPMD_DROPIN}"
        systemctl daemon-reload
        systemctl stop epmd.socket epmd.service 2>/dev/null || true
        systemctl start epmd.socket
    fi
}

start_failed() {
    journalctl -u "${SERVICE}" -n 40 --no-pager || true
    die "$1"
}

wait_running() {
    local i
    for (( i = 0; i < 90; i++ )); do
        rabbitmq-diagnostics -q check_running >/dev/null 2>&1 && return
        sleep 2
    done
    start_failed "RabbitMQ is not running after 3 minutes"
}

start_node() {
    if [[ "${OPT_FORCE_START}" == "true" ]]; then
        echo "starting without waiting for the rest of the cluster"
        ctl force_boot
    fi
    systemctl start "${SERVICE}" || start_failed "RabbitMQ did not start. If it is \
part of a cluster that was shut down, start the Pi that was stopped last first"
}

apply_config() {
    stage_files
    # Peers resolve through the hosts list: update it before anything else.
    put "${WORK}/inetrc" "${INETRC}" 0644
    if needs_restart; then
        if systemctl is-active --quiet "${SERVICE}"; then
            echo "restarting RabbitMQ with the new settings"
        fi
        systemctl stop "${SERVICE}"
        write_startup_files
        start_node
    elif ! systemctl is-active --quiet "${SERVICE}"; then
        start_node
    fi
    wait_running
    # A running node reads its hosts list only at startup: add new members now.
    local ip
    for ip in ${OPT_MEMBERS//,/ }; do
        [[ "${ip}" == "${SELF}" ]] && continue
        ctl eval "inet_db:add_host({${ip//./,}}, [\"$(name_for "${ip}")\"])." >/dev/null
    done
}

# What joining a cluster would erase here, if anything.
own_data() {
    local vhosts queues users
    vhosts="$(ctl list_vhosts -s name | grep -vcx '/' || true)"
    queues="$(ctl list_queues -s -p / name | grep -c . || true)"
    users="$(ctl list_users -s | cut -f1 | grep -vcxE 'admin|guest' || true)"
    (( vhosts + queues + users == 0 )) && return
    echo "${queues} queue(s), ${vhosts} extra virtual host(s) and ${users} user(s)"
}

# The first other member that answers on the cluster port.
live_member() {
    local ip
    for ip in ${OPT_MEMBERS//,/ }; do
        [[ "${ip}" == "${SELF}" ]] && continue
        if timeout 3 bash -c "</dev/tcp/${ip}/${DIST_PORT}" 2>/dev/null; then
            echo "${ip}"
            return
        fi
    done
}

join_cluster() {
    local live="$1" target data
    target="rabbit@$(name_for "${live}")"
    data="$(own_data)"
    [[ -z "${data}" ]] || die "this Pi has ${data} of its own, which joining would erase." \
        "Set up the Pi with your data first, or delete them here"
    echo "joining the cluster through ${target}"
    ctl stop_app
    ctl reset
    if ! ctl join_cluster "${target}"; then
        ctl start_app || true
        die "could not join ${target}: check it has the same Cluster key and member list"
    fi
    ctl start_app
    wait_running
    # Quorum queues made before this Pi joined get a copy here too.
    rabbitmq-queues -q grow "rabbit@${NAME}" all >/dev/null \
        || echo "warning: could not add this Pi to the existing quorum queues"
}

setup_cluster() {
    local live
    if [[ -n "$(cluster_peers)" ]]; then
        reconcile_peers forget
        return
    fi
    [[ -n "${OPT_MEMBERS}" ]] || return 0
    live="$(live_member)"
    if [[ -z "${live}" ]]; then
        echo "no other member is running: this Pi starts the cluster." \
            "Install on the others next, with the same list and key"
        return
    fi
    join_cluster "${live}"
}

set_admin_password() {
    if [[ -z "${OPT_ADMIN_PASSWORD}" ]]; then
        ctl list_users -s | cut -f1 | grep -qx admin \
            || die "there is no admin user yet: fill in Admin password"
        return
    fi
    # A definitions file with the hash, so the password is never on a command
    # line. The CLI reads it as the rabbitmq user.
    chown rabbitmq: "${WORK}"
    python3 - "${WORK}/admin.json" <<'PY'
import base64, hashlib, json, os, sys
salt = os.urandom(4)
digest = hashlib.sha256(salt + os.environ["OPT_ADMIN_PASSWORD"].encode()).digest()
user = {"name": "admin", "password_hash": base64.b64encode(salt + digest).decode(),
        "hashing_algorithm": "rabbit_password_hashing_sha256",
        "tags": ["administrator"], "limits": {}}
perm = {"user": "admin", "vhost": "/", "configure": ".*", "write": ".*", "read": ".*"}
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"users": [user], "permissions": [perm]}, f)
PY
    chown rabbitmq: "${WORK}/admin.json"
    ctl import_definitions "${WORK}/admin.json" >/dev/null
    rm -f "${WORK}/admin.json"
    echo "admin password set"
}

# Signs in to the management page, which checks the password end to end.
check_admin() {
    [[ -n "${OPT_ADMIN_PASSWORD}" ]] || return 0
    python3 - <<'PY' || die "RabbitMQ is up but signing in as admin failed"
import base64, os, time, urllib.error, urllib.request
auth = base64.b64encode(b"admin:" + os.environ["OPT_ADMIN_PASSWORD"].encode()).decode()
req = urllib.request.Request("http://127.0.0.1:15672/api/whoami",
                             headers={"Authorization": f"Basic {auth}"})
for attempt in range(30):
    try:
        urllib.request.urlopen(req, timeout=10)
        break
    except urllib.error.HTTPError:
        raise
    except OSError:
        time.sleep(2)
else:
    raise SystemExit("the management page is not answering")
print("signed in as admin")
PY
}

SELF="$(own_address)"
NAME="$(pinned_name)"
NAME="${NAME:-$(name_for "${SELF}")}"
check_request
if systemctl is-active --quiet "${SERVICE}" && [[ -f "${ENV_CONF}" ]]; then
    # Before any restart: a node still in use elsewhere must not be dropped.
    reconcile_peers check
fi
apply_config
systemctl enable --quiet "${SERVICE}"
rabbitmq-plugins -q enable rabbitmq_management >/dev/null
setup_cluster
set_admin_password
ctl delete_user guest >/dev/null 2>&1 || true
# Needed before a later RabbitMQ can be installed over this one.
ctl enable_feature_flag all >/dev/null 2>&1 \
    || echo "warning: some feature flags are not enabled yet; install again once every member is running"
check_admin
echo "RabbitMQ node rabbit@${NAME}: amqp://${SELF}:5672, management page http://${SELF}:15672"
if [[ -n "${OPT_MEMBERS}" ]]; then
    echo "cluster: $(ctl cluster_status --formatter json \
        | python3 -c 'import json,sys; print(", ".join(json.load(sys.stdin)["running_nodes"]))')"
fi
