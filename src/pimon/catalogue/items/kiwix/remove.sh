#!/usr/bin/env bash
set -euo pipefail
# The ZIM files and their library file stay in the library folder.
systemctl disable --quiet --now kiwix-serve.service 2>/dev/null || true
rm -f /etc/systemd/system/kiwix-serve.service
systemctl daemon-reload
if id kiwix >/dev/null 2>&1; then
    userdel kiwix
fi
