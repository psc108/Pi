"""pimon-hub entry point."""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
from pathlib import Path

from pimon.common import ConfigError
from pimon.hub.config import DEFAULT_CONFIG_PATH, HubConfig


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="pimon-hub", description="pimon central hub")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the hub")
    serve.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    check = sub.add_parser("check-config", help="validate the config file and exit")
    check.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    sub.add_parser("hash-password", help="prompt for a password and print its hash")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    log = logging.getLogger("pimon.hub")

    if args.command == "hash-password":
        from pimon.hub.auth import hash_password

        first = getpass.getpass("Password: ")
        if len(first) < 12:
            log.error("password must be at least 12 characters")
            return 2
        if getpass.getpass("Repeat: ") != first:
            log.error("passwords do not match")
            return 2
        print(hash_password(first))
        return 0

    try:
        cfg = HubConfig.load(args.config)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    if args.command == "check-config":
        print(f"OK: {len(cfg.nodes)} node(s) configured")
        return 0

    if cfg.proxy_auth is not None:
        log.info(
            "sign-in through the front door; password login %s",
            "only from this host" if cfg.auth else "off",
        )
    if not cfg.login_configured:
        log.warning("dashboard authentication is DISABLED (no 'auth' in config)")
        gated = [n.name for n in cfg.nodes if n.admin_token_file is not None]
        if gated:
            log.warning(
                "service control is OFF for %s: it requires dashboard 'auth'",
                ", ".join(gated),
            )

    import uvicorn

    from pimon.hub.app import create_app

    uvicorn.run(
        create_app(cfg),
        host=cfg.listen_host,
        port=cfg.listen_port,
        log_level=cfg.log_level,
        ssl_certfile=str(cfg.tls_certfile) if cfg.tls_certfile else None,
        ssl_keyfile=str(cfg.tls_keyfile) if cfg.tls_keyfile else None,
        access_log=False,
        # uvicorn would otherwise replace the peer address with X-Forwarded-For
        # on connections from 127.0.0.1, so the front door (NGINX on loopback)
        # would look like the browser's LAN address. pimon reads X-Real-IP
        # itself, and only after checking the proxy secret.
        proxy_headers=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
