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
    # None = not yet probed, False = node has no reachable router, True = has one.
    router_enabled: bool | None = None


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
        self._router_task: asyncio.Task[None] | None = None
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
        self._router_task = asyncio.create_task(
            self._run_router(), name="pimon-router-poller"
        )

    async def stop(self) -> None:
        for task in (self._task, self._router_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        for client in self._clients.values():
            await client.aclose()

    async def _run(self) -> None:
        while True:
            started = time.monotonic()
            await self.poll_all()
            await self._maybe_prune()
            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.5, self.cfg.poll_interval_s - elapsed))

    async def _run_router(self) -> None:
        # A separate, slower loop: router polls open a USP session and can take
        # seconds, so they must never stall the 5 s metrics loop.
        await asyncio.sleep(2.0)  # let the first metrics poll set online status
        while True:
            states = list(self.nodes.values())
            await asyncio.gather(
                *(self.poll_router(s) for s in states), return_exceptions=True
            )
            await asyncio.sleep(self.cfg.router_poll_interval_s)

    async def poll_router(self, state: NodeState) -> None:
        """Sample per-device WAN byte counters from a node's router, if it has
        one. Best-effort: never marks the node down, never raises."""
        node = state.config
        if not state.online or state.router_enabled is False:
            return
        if node.admin_token_file is None:
            state.router_enabled = False
            return
        try:
            if state.admin_token is None:
                state.admin_token = await asyncio.to_thread(
                    read_secret, node.admin_token_file
                )
            headers = {"Authorization": f"Bearer {state.admin_token}"}
            client = self.client(node)
            # USP session can take several seconds; override the short default.
            resp = await client.get(
                "/api/v1/router/clients", headers=headers, timeout=35.0
            )
            if resp.status_code in (403, 404):
                state.router_enabled = False  # no router on this node
                return
            if resp.status_code == 401:
                state.admin_token = None
                return
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ConfigError, ValueError) as exc:
            # Transient (router briefly unreachable, timeout): try again later.
            log.debug("router poll for %s failed: %s", node.name, exc)
            return
        state.router_enabled = True
        rows = [
            {
                "mac": c["mac"],
                "name": c.get("hostname"),
                "ip": c.get("ip"),
                "rx": c.get("wan_bytes_recv"),
                "tx": c.get("wan_bytes_sent"),
            }
            for c in (data.get("clients") or [])
            if c.get("mac") and (c.get("wan_bytes_recv") or c.get("wan_bytes_sent"))
        ]
        if rows:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    self.store.client_write, node.name, time.time(), rows
                )
        # Maintain blocks/pauses/schedules: when the router has active intent,
        # re-apply it each cadence so schedule windows open and close on time,
        # elapsed pauses lift, and Drop rules follow devices' current addresses.
        if data.get("reconcile_due"):
            with contextlib.suppress(httpx.HTTPError, ConfigError):
                await client.post(
                    "/api/v1/router/reconcile", headers=headers, timeout=40.0
                )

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
