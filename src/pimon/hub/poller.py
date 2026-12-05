"""Async poller: fetches every agent each interval and records history."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from pimon.common import ConfigError, read_secret
from pimon.hub.config import HubConfig, NodeConfig
from pimon.hub.store import Store, flatten_metrics

log = logging.getLogger(__name__)


@dataclass
class NodeState:
    config: NodeConfig
    online: bool = False
    last_seen: float | None = None
    last_error: str | None = None
    info: dict[str, Any] | None = None
    info_fetched: float = 0.0
    metrics: dict[str, Any] | None = None
    consecutive_failures: int = 0
    latency_ms: float | None = None
    token: str | None = field(default=None, repr=False)
    admin_token: str | None = field(default=None, repr=False)


class Poller:
    def __init__(
        self,
        cfg: HubConfig,
        store: Store,
        transport: httpx.AsyncBaseTransport | None = None,
        extra_nodes: list[NodeConfig] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.nodes: dict[str, NodeState] = {
            n.name: NodeState(config=n) for n in [*cfg.nodes, *(extra_nodes or [])]
        }
        self.transport = transport
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._task: asyncio.Task[None] | None = None
        self._last_prune = 0.0

    def client(self, node: NodeConfig) -> httpx.AsyncClient:
        client = self._clients.get(node.name)
        if client is None:
            verify: bool | str = str(node.ca_file) if node.ca_file else node.verify_tls
            if not node.verify_tls:
                log.warning("TLS verification DISABLED for node %s", node.name)
            client = httpx.AsyncClient(
                base_url=node.url,
                timeout=self.cfg.request_timeout_s,
                verify=verify,
                transport=self.transport,
            )
            self._clients[node.name] = client
        return client

    def add_node(self, node: NodeConfig) -> None:
        """Start polling a node that joined while the hub runs."""
        self.nodes[node.name] = NodeState(config=node)

    async def remove_node(self, name: str) -> None:
        self.nodes.pop(name, None)
        client = self._clients.pop(name, None)
        if client is not None:
            await client.aclose()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="pimon-poller")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        for client in self._clients.values():
            await client.aclose()

    async def _run(self) -> None:
        while True:
            started = time.monotonic()
            await self.poll_all()
            await self._maybe_prune()
            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.5, self.cfg.poll_interval_s - elapsed))

    async def poll_all(self) -> None:
        states = list(self.nodes.values())  # nodes may join or leave meanwhile
        await asyncio.gather(*(self.poll_node(state) for state in states))

    async def poll_node(self, state: NodeState) -> None:
        node = state.config
        try:
            if state.token is None:
                state.token = await asyncio.to_thread(read_secret, node.token_file)
            headers = {"Authorization": f"Bearer {state.token}"}
            client = self.client(node)
            started = time.monotonic()
            resp = await client.get("/api/v1/metrics", headers=headers)
            resp.raise_for_status()
            state.latency_ms = round((time.monotonic() - started) * 1000, 1)
            metrics = resp.json()
            if time.time() - state.info_fetched > self.cfg.info_refresh_s:
                info_resp = await client.get("/api/v1/info", headers=headers)
                info_resp.raise_for_status()
                state.info = info_resp.json()
                state.info_fetched = time.time()
        except ConfigError as exc:
            self._fail(state, str(exc))
            return
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                # Re-read the token next time in case it was rotated.
                state.token = None
            self._fail(state, f"HTTP {exc.response.status_code} from agent")
            return
        except (httpx.HTTPError, ValueError) as exc:
            self._fail(
                state,
                f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__,
            )
            return

        if not state.online:
            log.info("node %s is online", node.name)
        state.online = True
        state.last_seen = time.time()
        state.last_error = None
        state.consecutive_failures = 0
        state.metrics = metrics
        ts = metrics.get("timestamp") or state.last_seen
        try:
            await asyncio.to_thread(
                self.store.write, node.name, ts, flatten_metrics(metrics)
            )
        except Exception:  # noqa: BLE001 - storage failure must not mark node down
            log.exception("failed to store metrics for %s", node.name)

    def _fail(self, state: NodeState, reason: str) -> None:
        state.consecutive_failures += 1
        if state.online or state.consecutive_failures == 1:
            log.warning("node %s unreachable: %s", state.config.name, reason)
        state.online = False
        state.last_error = reason

    async def _maybe_prune(self) -> None:
        now = time.time()
        if now - self._last_prune < 3600:
            return
        self._last_prune = now
        cutoff = now - self.cfg.retention_days * 86400
        deleted = await asyncio.to_thread(self.store.prune, cutoff)
        if deleted:
            log.info(
                "pruned %d samples older than %.1f days",
                deleted,
                self.cfg.retention_days,
            )
