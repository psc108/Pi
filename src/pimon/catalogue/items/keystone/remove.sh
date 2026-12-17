#!/usr/bin/env bash
set -euo pipefail
# The shared address goes first, so another Keystone Pi takes over cleanly.
for unit in keystone-address keystone keystone-db-proxy; do
    systemctl disable --quiet --now "${unit}.service" 2>/dev/null || true
    rm -f "/etc/systemd/system/${unit}.service"
done
systemctl daemon-reload
rm -rf /opt/keystone /etc/keystone
if id keystone >/dev/null 2>&1; then
    userdel keystone
fi
