#!/usr/bin/env bash
set -euo pipefail
readonly ETC=/etc/rabbitmq
readonly SERVICE=rabbitmq-server.service

# In a cluster, leave it cleanly so the others stop counting on this Pi. Its
# copy of the data is wiped; the others have it all.
name="$(sed -n 's/^NODENAME=//p' "${ETC}/rabbitmq-env.conf" 2>/dev/null || true)"
if [[ -n "${name}" ]] && systemctl is-active --quiet "${SERVICE}"; then
    others="$(rabbitmqctl -q cluster_status --formatter json 2>/dev/null | python3 -c '
import json, sys
s = json.load(sys.stdin)
print(len(set(s.get("disk_nodes", []) + s.get("ram_nodes", [])) - {sys.argv[1]}))
' "${name}" || echo 0)"
    if (( others > 0 )); then
        echo "leaving the cluster"
        rabbitmq-queues -q shrink "${name}" >/dev/null || true
        rabbitmqctl -q stop_app
        if rabbitmqctl -q reset; then
            rm -f "${ETC}/rabbitmq-env.conf" "${ETC}/erl_inetrc" "${ETC}/pimon-cluster-key"
        else
            echo "warning: could not leave the cluster cleanly. Install again on the" \
                "other Pis with this one left out of Cluster members"
        fi
    fi
fi
systemctl stop "${SERVICE}" || true
# The node name stays (on a Pi that kept its data), so installing again finds it.
rm -f "${ETC}/conf.d/90-pimon.conf"
if [[ -f /etc/systemd/system/epmd.socket.d/pimon.conf ]]; then
    rm -f /etc/systemd/system/epmd.socket.d/pimon.conf
    systemctl daemon-reload
    systemctl restart epmd.socket 2>/dev/null || true
fi
