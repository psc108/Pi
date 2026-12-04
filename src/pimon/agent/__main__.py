"""pimon-agent entry point."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from pimon.agent.config import DEFAULT_CONFIG_PATH, AgentConfig
from pimon.common import ConfigError, read_secret


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pimon-agent", description="Raspberry Pi monitoring agent"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"agent config file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="collect one snapshot, print it as JSON and exit (no config needed)",
    )
    return parser.parse_args(argv)


def _print_once() -> int:
    from pimon.agent.collectors import Sampler

    sampler = Sampler()
    sampler.start()
    # Wait one interval so rate-based fields are populated.
    time.sleep(2)
    sampler.sample_once()
    sampler.updates_once()
    json.dump(
        {"info": sampler.info, "metrics": sampler.snapshot()},
        sys.stdout,
        indent=2,
        default=str,
    )
    sys.stdout.write("\n")
    sampler.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if args.once:
        return _print_once()

    try:
        cfg = AgentConfig.load(args.config)
        token = read_secret(cfg.token_file)
    except ConfigError as exc:
        logging.getLogger("pimon.agent").error("%s", exc)
        return 2

    import uvicorn

    from pimon.agent.app import create_app
    from pimon.agent.collectors import Sampler

    sampler = Sampler(
        sample_interval=cfg.sample_interval_s,
        slow_interval=cfg.slow_interval_s,
        updates_interval=cfg.updates_interval_s,
    )
    uvicorn.run(
        create_app(sampler, token),
        host=cfg.listen_host,
        port=cfg.listen_port,
        log_level=cfg.log_level,
        ssl_certfile=str(cfg.tls_certfile) if cfg.tls_certfile else None,
        ssl_keyfile=str(cfg.tls_keyfile) if cfg.tls_keyfile else None,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
