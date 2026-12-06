"""pimon-helper entry point: answer one request on stdin/stdout.

systemd runs this per connection (Accept=yes) with the socket as stdin and
stdout. Run by hand for testing:

    echo '{"op": "list_services"}' | sudo pimon-helper
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import pwd
import socket
import struct
import sys
from pathlib import Path
from typing import Any

from pimon.common import ConfigError
from pimon.helper.config import DEFAULT_CONFIG_PATH, HelperConfig
from pimon.helper.ops import Helper
from pimon.helper.protocol import MAX_MESSAGE_BYTES, HelperError

log = logging.getLogger("pimon.helper")


def _peer_uid(fd: int) -> int | None:
    """UID of the process on the other end of the socket, or None if not a socket."""
    try:
        sock = socket.socket(fileno=os.dup(fd))
    except OSError:
        return None
    try:
        if sock.family != socket.AF_UNIX:
            return None
        creds = sock.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        _pid, uid, _gid = struct.unpack("3i", creds)
        return uid
    finally:
        sock.close()


def _respond(resp: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pimon-helper", description="pimon privileged helper (one request)"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    try:
        cfg = HelperConfig.load(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        _respond(
            HelperError(
                "internal", "helper config is invalid; see journal"
            ).to_response()
        )
        return 2

    # Read before any refusal: closing a socket with unread data resets it and
    # the caller would never see the error.
    raw = sys.stdin.buffer.readline(MAX_MESSAGE_BYTES + 1)
    peer = _peer_uid(0)
    if peer is not None:
        try:
            allowed = {0, pwd.getpwnam(cfg.client_user).pw_uid}
        except KeyError:
            allowed = {0}
        if peer not in allowed:
            log.warning("refused request from uid %d", peer)
            _respond(HelperError("invalid", "caller not permitted").to_response())
            return 1

    if len(raw) > MAX_MESSAGE_BYTES:
        _respond(HelperError("invalid", "request too large").to_response())
        return 1
    try:
        request = json.loads(raw)
    except ValueError:
        _respond(HelperError("invalid", "request is not valid JSON").to_response())
        return 1

    if isinstance(request, dict) and request.get("op") not in (
        "list_services",
        "describe",
        "read_file",
        "deploy_status",
        "os_status",
        "stress_status",
        "image_status",
        "image_disks",
    ):
        log.info(
            "request from uid %s: op=%s service=%s action=%s file=%s apply=%s",
            peer,
            request.get("op"),
            request.get("service"),
            request.get("action"),
            request.get("file"),
            request.get("apply"),
        )
    resp = Helper(cfg, config_path=args.config).handle(request)
    if not resp["ok"]:
        log.warning("request failed: %s: %s", resp["code"], resp["message"])
    _respond(resp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
