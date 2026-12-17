#!/usr/bin/env bash
set -euo pipefail
# A clean stop tells the rest of a cluster this Pi is leaving, so they carry on.
systemctl stop mariadb.service || true
rm -f /etc/mysql/mariadb.conf.d/90-pimon.cnf
