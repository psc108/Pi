#!/usr/bin/env bash
# Sets up MariaDB on its own or as a Galera cluster member. Safe to run again.
set -euo pipefail

readonly CONF=/etc/mysql/mariadb.conf.d/90-pimon.cnf
readonly DATA=/var/lib/mysql
readonly PROVIDER=/usr/lib/galera/libgalera_smm.so
readonly GALERA_PORT=4567

die() { echo "ERROR: $*" >&2; exit 1; }
# As root over the local socket, which needs no password.
sql() { mariadb --batch --skip-column-names -e "$1"; }
wsrep() { sql "SHOW GLOBAL STATUS LIKE 'wsrep_$1'" 2>/dev/null | cut -f2; }
in_cluster() { [[ "$(wsrep cluster_status)" == "Primary" && "$(wsrep ready)" == "ON" ]]; }
clustered_config() { [[ -f "${CONF}" ]] && grep -q '^wsrep_on = ON$' "${CONF}"; }

my_address() {
    local ip
    for ip in ${OPT_MEMBERS//,/ }; do
        if ip -4 -o addr show | grep -qF " ${ip}/"; then
            echo "${ip}"
            return
        fi
    done
}

# The first other member that answers on the cluster port.
live_member() {
    local ip
    for ip in ${OPT_MEMBERS//,/ }; do
        [[ "${ip}" == "${SELF}" ]] && continue
        if timeout 3 bash -c "</dev/tcp/${ip}/${GALERA_PORT}" 2>/dev/null; then
            echo "${ip}"
            return
        fi
    done
}

user_databases() {
    sql "SELECT GROUP_CONCAT(schema_name SEPARATOR ', ') FROM information_schema.schemata
         WHERE schema_name NOT IN ('information_schema','mysql','performance_schema','sys')" \
        | sed 's/^NULL$//'
}

render_config() {
    local ram_mb
    ram_mb=$(( $(awk '/^MemTotal:/ {print $2}' /proc/meminfo) / 1024 ))
    cat <<CNF
# Written by pimon (catalogue item: mysql). Changes here are overwritten;
# put your own settings in a file that sorts after this one.
[mariadbd]
# Who may connect is up to the firewall.
bind-address = 0.0.0.0
# A quarter of the RAM, so other services fit on the same Pi.
innodb_buffer_pool_size = $(( ram_mb / 4 ))M
CNF
    [[ -n "${OPT_MEMBERS}" ]] || return 0
    cat <<CNF

# Galera cluster
wsrep_on = ON
wsrep_provider = ${PROVIDER}
wsrep_cluster_name = pimon
wsrep_cluster_address = gcomm://${OPT_MEMBERS}
wsrep_node_address = ${SELF}
wsrep_node_name = $(hostname)
wsrep_sst_method = rsync
binlog_format = ROW
default_storage_engine = InnoDB
innodb_autoinc_lock_mode = 2
CNF
}

write_config() {
    local tmp
    tmp="$(mktemp "${CONF}.XXXXXX")"
    render_config >"${tmp}"
    chmod 0644 "${tmp}"
    mv "${tmp}" "${CONF}"
}

start_failed() {
    journalctl -u mariadb.service -n 40 --no-pager || true
    die "$1"
}

bootstrap() {
    echo "starting a new cluster from this Pi's data"
    systemctl stop mariadb.service
    # Galera itself refuses this on a Pi that was not the last one running.
    galera_new_cluster || start_failed "could not start the cluster. If it was running \
before, start it on the Pi that was shut down last"
}

wait_synced() {
    local i
    for (( i = 0; i < 150; i++ )); do
        if in_cluster && [[ "$(wsrep local_state_comment)" == "Synced" ]]; then
            echo "in the cluster: $(wsrep cluster_size) member(s)," \
                "$(wsrep incoming_addresses)"
            return
        fi
        sleep 2
    done
    start_failed "not in sync with the cluster after 5 minutes"
}

setup_single() {
    local size
    if clustered_config; then
        size="$(wsrep cluster_size || true)"
        if in_cluster && (( size > 1 )); then
            die "this Pi is in a cluster of ${size}. Remove MySQL from the other Pis" \
                "first, or fill in Cluster members"
        fi
        echo "leaving cluster mode; the data stays"
        systemctl stop mariadb.service
        # Out of date from here on: a later cluster must not trust it.
        rm -f "${DATA}/grastate.dat" "${DATA}/gvwstate.dat"
    fi
    write_config
    systemctl restart mariadb.service || start_failed "MariaDB did not start"
}

setup_member() {
    local live before="" names
    [[ "${OPT_MEMBERS}" == *,* ]] || die "Cluster members needs at least two addresses"
    [[ -n "${SELF}" ]] || die "none of the Cluster members (${OPT_MEMBERS}) is this Pi's address"
    [[ -f "${PROVIDER}" ]] || die "${PROVIDER} is missing"

    if clustered_config && in_cluster; then
        before="$(grep -v '^wsrep_cluster_address' "${CONF}")"
        write_config
        # The address list is only read at startup, so a running member can
        # take a new one without leaving the cluster.
        if [[ "${before}" == "$(grep -v '^wsrep_cluster_address' "${CONF}")" ]]; then
            echo "already in the cluster; member list updated without a restart"
        elif (( $(wsrep cluster_size) > 1 )); then
            systemctl restart mariadb.service || start_failed "MariaDB did not rejoin"
        else
            bootstrap
        fi
        wait_synced
        return
    fi

    live="$(live_member)"
    if [[ "${OPT_START_CLUSTER}" == "true" ]]; then
        [[ -z "${live}" ]] || die "the cluster is already running on ${live}." \
            "Untick 'Start the cluster' to join it"
        write_config
        bootstrap
    else
        [[ -n "${live}" ]] || die "no other member answers on port ${GALERA_PORT}." \
            "Set up the first Pi with this same member list and 'Start the cluster' ticked," \
            "then try again"
        # Joining replaces everything here with the cluster's data.
        if ! clustered_config; then
            systemctl start mariadb.service || start_failed "MariaDB did not start"
            names="$(user_databases)"
            [[ -z "${names}" ]] || die "this Pi has databases of its own (${names})," \
                "which joining would erase. Copy them to the cluster and drop them here first"
        fi
        write_config
        echo "joining the cluster through ${live}; copying the data can take a while"
        systemctl restart mariadb.service || start_failed "could not join the cluster"
    fi
    wait_synced
}

set_admin_password() {
    if [[ -z "${OPT_ADMIN_PASSWORD}" ]]; then
        [[ -n "$(sql "SELECT 1 FROM mysql.global_priv WHERE user = 'admin' AND host = '%'")" ]] \
            || die "there is no admin account yet: fill in Admin password"
        return
    fi
    # On stdin, so it never shows in the process list. The form refuses quotes
    # and backslashes.
    mariadb <<SQL
CREATE USER IF NOT EXISTS 'admin'@'%' IDENTIFIED BY '${OPT_ADMIN_PASSWORD}';
ALTER USER 'admin'@'%' IDENTIFIED BY '${OPT_ADMIN_PASSWORD}';
GRANT ALL PRIVILEGES ON *.* TO 'admin'@'%' WITH GRANT OPTION;
SQL
    echo "admin password set"
}

SELF="$(my_address)"
if [[ -n "${OPT_MEMBERS}" ]]; then
    setup_member
else
    setup_single
fi
systemctl enable --quiet mariadb.service
set_admin_password
