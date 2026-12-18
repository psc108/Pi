"""The Kiwix library: every ZIM file the Kiwix catalogue item can download.

Fetched from library.kiwix.org on first use and kept for a few hours: Kiwix
publishes new editions every month and takes old ones down, so a list shipped
with pimon would soon point at files that are gone.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx
from fastapi import HTTPException

from pimon.catalogue.zim import LIBRARY_URL, ZimError, parse_library

log = logging.getLogger("pimon.hub.kiwix")

LIBRARY_TTL_S = 6 * 3600
_MAX_BYTES = 64 << 20


class KiwixLibrary:
    def __init__(self, url: str = LIBRARY_URL, ttl_s: float = LIBRARY_TTL_S) -> None:
        self.url = url
        self.ttl_s = ttl_s
        self._cached: tuple[float, list[dict[str, Any]]] | None = None
        self._lock = asyncio.Lock()

    async def entries(
        self, refresh: bool = False
    ) -> tuple[float, list[dict[str, Any]]]:
        async with self._lock:
            if (
                not refresh
                and self._cached
                and time.time() - self._cached[0] < self.ttl_s
            ):
                return self._cached
            try:
                async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
                    resp = await c.get(self.url)
                    resp.raise_for_status()
                if len(resp.content) > _MAX_BYTES:
                    raise ZimError("the Kiwix library is unexpectedly large")
                entries = await asyncio.to_thread(parse_library, resp.content)
            except (httpx.HTTPError, ZimError) as exc:
                if self._cached:
                    log.warning("kiwix: keeping the cached library: %s", exc)
                    return self._cached
                raise HTTPException(
                    502, f"cannot fetch the Kiwix library: {exc}"
                ) from exc
            log.info("kiwix: library fetched, %d ZIM files", len(entries))
            self._cached = (time.time(), entries)
            return self._cached

    async def find(self, paths: list[str]) -> list[dict[str, Any]]:
        """The entries for `paths`, all of which must be in the library."""
        _, entries = await self.entries()
        by_path = {e["path"]: e for e in entries}
        missing = [p for p in paths if p not in by_path]
        if missing:
            raise HTTPException(
                404, f"not in the Kiwix library (it may have a newer edition): "
                f"{', '.join(missing)}",
            )  # fmt: skip
        return [by_path[p] for p in paths]
