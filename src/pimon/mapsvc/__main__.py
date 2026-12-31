"""`python -m pimon.mapsvc`: run the map service (pimon-map.service)."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import uvicorn

from pimon.mapsvc import DATA_DIR, SOCKET


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pimon.mapsvc")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--socket", type=Path, default=SOCKET)
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=args.log_level.upper(), format="%(levelname)s %(name)s: %(message)s"
    )
    if not args.data_dir.is_dir():
        logging.error("data folder %s is missing", args.data_dir)
        return 2
    from pimon.mapsvc.app import create_map_app

    # The databases and snapshots are for this service and the agent's group.
    os.umask(0o027)
    args.socket.unlink(missing_ok=True)
    config = uvicorn.Config(
        create_map_app(args.data_dir),
        uds=str(args.socket),
        log_level=args.log_level,
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
