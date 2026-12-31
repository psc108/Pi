from __future__ import annotations

import hashlib
import logging
import mimetypes
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response

from pimon import __version__
from pimon.hub.assess import Assessments, create_assess_router
from pimon.hub.auth import AuthMiddleware
from pimon.hub.cluster import Registry, create_cluster_router
from pimon.hub.config import HubConfig
from pimon.hub.control import AgentControl, create_router
from pimon.hub.images import ImageStore, create_images_router
from pimon.hub.maphost import MapHost, create_maphost_router
from pimon.hub.maps import Maps, create_maps_router
from pimon.hub.poller import NodeState, Poller
from pimon.hub.profiles import Profiles, create_profiles_router
from pimon.hub.scanner import get_subnet_diagnostic, nmap_available, scan_network
from pimon.hub.store import Store

log = logging.getLogger("pimon.hub")
# MapLibre is an ES module; older Pythons don't know .mjs is JavaScript.
mimetypes.add_type("text/javascript", ".mjs")
STATIC_DIR = Path(__file__).parent / "static"
UI_HEADER = "X-Pimon-UI"


def ui_build() -> str:
    """A fingerprint of the dashboard's files. Open pages compare it with the
    one they loaded with, and offer a reload once a deploy changes it."""
    h = hashlib.sha256()
    for f in sorted(p for p in STATIC_DIR.rglob("*") if p.is_file()):
        h.update(f.relative_to(STATIC_DIR).as_posix().encode() + b"\0")
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


class RevalidatingStaticFiles(StaticFiles):
    """Make browsers revalidate the UI on every load (cheap 304 via ETag).

    Without Cache-Control, browsers cache app.js heuristically and keep running
    the old dashboard after an upgrade.
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


MAX_HISTORY_MINUTES = 60 * 24 * 31


def _summary(
    state: NodeState, control: bool = False, group: str | None = None
) -> dict[str, Any]:
    m = state.metrics or {}
    info = state.info or {}
    power = m.get("power") or {}
    system = m.get("system") or {}
    root = next((d for d in m.get("disks") or [] if d.get("mountpoint") == "/"), None)
    return {
        "name": state.config.name,
        "url": state.config.url,
        "online": state.online,
        "last_seen": state.last_seen,
        "last_error": state.last_error,
        "latency_ms": state.latency_ms,
        "hostname": info.get("hostname"),
        "model": info.get("model"),
        "os": (info.get("os") or {}).get("pretty_name"),
        "uptime_s": m.get("uptime_s"),
        "cpu_percent": (m.get("cpu") or {}).get("percent"),
        "load1": ((m.get("cpu") or {}).get("load") or {}).get("1m"),
        "soc_c": (m.get("thermal") or {}).get("soc_c"),
        "memory_percent": (m.get("memory") or {}).get("percent"),
        "root_disk_percent": root.get("percent") if root else None,
        "throttled": power.get("throttled"),
        "updates": (system.get("updates") or {}).get("count"),
        "failed_units": len(system.get("failed_units") or []),
        "failed_unit_names": list(system.get("failed_units") or []),
        "reboot_required": system.get("reboot_required"),
        "control": control,
        "group": group,
    }


def create_app(
    cfg: HubConfig, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    store = Store(cfg.database)
    registry = Registry(store, cfg.database.parent / "nodes")
    static = {n.name for n in cfg.nodes}
    joined = []
    for node in registry.joined():
        if node.name in static:
            log.warning("joined node %s is also in hub.yaml; using hub.yaml", node.name)
        else:
            joined.append(node)
    poller = Poller(cfg, store, transport=transport, extra_nodes=joined)
    control = AgentControl(cfg, poller)
    assessments = Assessments(cfg, store, poller, control)
    images = ImageStore(cfg, store)
    profiles = Profiles(store)
    maps = Maps(poller, control, transport=transport)
    map_host = MapHost(cfg, store, poller, control, maps, transport=transport)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await poller.start()
        assessments.start()
        images.start()
        yield
        await images.stop()
        await map_host.stop()
        await maps.close()
        await assessments.stop()
        await poller.stop()
        store.close()

    app = FastAPI(
        title="pimon hub",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
    )
    app.state.poller = poller
    app.state.store = store
    app.state.registry = registry
    app.state.assessments = assessments
    app.state.images = images
    app.add_middleware(AuthMiddleware, cfg=cfg)
    build = ui_build()

    @app.middleware("http")
    async def _ui_build(request: Request, call_next: Any) -> Response:
        resp: Response = await call_next(request)
        resp.headers[UI_HEADER] = build
        return resp

    def _node(name: str) -> NodeState:
        state = poller.nodes.get(name)
        if state is None:
            raise HTTPException(status_code=404, detail=f"unknown node {name!r}")
        return state

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/me")
    def me(request: Request) -> dict[str, Any]:
        """Who the dashboard is signed in as, so it can hide what they can't do."""
        return {
            "user": request.scope.get("pimon.user"),
            "role": request.scope.get("pimon.role"),
            "via": request.scope.get("pimon.via"),
            "login_configured": cfg.login_configured,
        }

    @app.get("/api/nodes")
    def list_nodes() -> dict[str, Any]:
        members = registry.memberships()
        return {
            "poll_interval_s": cfg.poll_interval_s,
            "server_time": time.time(),
            "groups": registry.groups(),
            "nodes": [
                _summary(s, cfg.control_enabled(s.config), members.get(name))
                for name, s in list(poller.nodes.items())
            ],
        }

    @app.get("/api/failed-units")
    def failed_units() -> dict[str, Any]:
        """Every failed systemd unit across the fleet, as each node last
        reported it (the agents check once a minute, and right after an
        action)."""
        members = registry.memberships()
        rows = []
        for name, state in list(poller.nodes.items()):
            system = (state.metrics or {}).get("system") or {}
            names = system.get("failed_units")
            details = {
                d.get("unit"): d for d in system.get("failed_unit_details") or []
            }
            rows.append(
                {
                    "node": name,
                    "group": members.get(name),
                    "online": state.online,
                    "last_seen": state.last_seen,
                    "control": cfg.control_enabled(state.config),
                    # None: the node could not list its units (or never answered).
                    "units": (
                        None
                        if names is None
                        else [details.get(u) or {"unit": u} for u in names]
                    ),
                }
            )
        return {"server_time": time.time(), "nodes": rows}

    @app.get("/api/nodes/{name}")
    def node_detail(name: str) -> dict[str, Any]:
        state = _node(name)
        return {
            "summary": _summary(
                state, cfg.control_enabled(state.config), registry.group_of(name)
            ),
            "info": state.info,
            "metrics": state.metrics,
        }

    @app.get("/api/nodes/{name}/history")
    def node_history(
        name: str,
        metrics: str = Query(..., description="comma-separated metric names"),
        minutes: int = Query(60, ge=1, le=MAX_HISTORY_MINUTES),
    ) -> dict[str, Any]:
        _node(name)
        wanted = [m.strip() for m in metrics.split(",") if m.strip()][:20]
        if not wanted:
            raise HTTPException(status_code=422, detail="no metrics requested")
        since = time.time() - minutes * 60
        return {
            "node": name,
            "minutes": minutes,
            "series": store.history(name, wanted, since),
        }

    @app.get("/api/nodes/{name}/router/usage")
    def router_usage(
        name: str,
        minutes: int = Query(1440, ge=1, le=MAX_HISTORY_MINUTES),
    ) -> dict[str, Any]:
        _node(name)
        since = time.time() - minutes * 60
        return {"node": name, "minutes": minutes, **store.client_usage(name, since)}

    @app.get("/api/nodes/{name}/router/activity")
    def router_activity(
        name: str,
        minutes: int = Query(1440, ge=1, le=MAX_HISTORY_MINUTES),
    ) -> dict[str, Any]:
        _node(name)
        since = time.time() - minutes * 60
        return {"node": name, "minutes": minutes, **store.client_activity(name, since)}

    @app.get("/api/nodes/{name}/router/speedtests")
    def router_speedtests(
        name: str,
        limit: int = Query(50, ge=1, le=500),
    ) -> dict[str, Any]:
        _node(name)
        return {"node": name, **store.speedtest_history(name, limit)}

    @app.get("/api/nodes/{name}/router/usage/{mac}")
    def router_usage_client(
        name: str,
        mac: str,
        minutes: int = Query(1440, ge=1, le=MAX_HISTORY_MINUTES),
    ) -> dict[str, Any]:
        _node(name)
        since = time.time() - minutes * 60
        return {
            "node": name,
            "mac": mac.upper(),
            "minutes": minutes,
            "series": store.client_series(name, mac.upper(), since),
        }

    # ---- Network scanning for Raspberry Pi discovery ----

    @app.get("/api/scan-network/status")
    def scan_network_status() -> dict[str, Any]:
        """Check if network scanning is available (nmap installed)."""
        known_ips = {
            s.config.url.split("//")[1].split(":")[0]
            for s in poller.nodes.values()
            if s.config.url.startswith("http")
        }
        diag = get_subnet_diagnostic()
        return {
            "available": nmap_available(),
            "known_ips": list(known_ips),
            "subnets": diag["detected_subnets"],
            "detection_method": diag["detection_method"],
            "diagnostic": diag,
        }

    @app.post("/api/scan-network")
    async def run_scan_network(
        subnet: str | None = None,
        pis_only: bool = False,
    ) -> dict[str, Any]:
        """Scan the local network for Raspberry Pi devices.

        Requires nmap to be installed. Returns devices with MAC addresses
        matching Raspberry Pi Foundation OUI prefixes.
        """
        if not nmap_available():
            raise HTTPException(
                status_code=503,
                detail="nmap is not installed. Install with: sudo apt install nmap",
            )
        # Get IPs of already-known nodes to mark them
        known_ips = {
            s.config.url.split("//")[1].split(":")[0]: s.config.name
            for s in poller.nodes.values()
            if s.config.url.startswith("http")
        }
        try:
            devices = await scan_network(
                subnet=subnet, check_agent_port=True, pis_only=pis_only
            )
        except RuntimeError as e:
            raise HTTPException(status_code=500, detail=str(e)) from e
        # Annotate devices with known node names
        results = []
        for d in devices:
            info = d.to_dict()
            info["known_as"] = known_ips.get(d.ip)
            results.append(info)
        return {
            "devices": results,
            "pis_found": sum(1 for d in devices if d.is_pi),
            "total_found": len(devices),
        }

    app.include_router(create_router(cfg, poller, store, control, assessments))
    app.include_router(create_cluster_router(cfg, poller, store, registry, assessments))
    app.include_router(create_assess_router(poller, assessments))
    app.include_router(create_profiles_router(store, profiles))
    # The map host's fixed paths first: the base-map routes start with {node}.
    app.include_router(create_maphost_router(map_host))
    app.include_router(create_maps_router(maps))
    app.include_router(
        create_images_router(cfg, store, images, control, poller, registry, profiles)
    )
    app.mount("/", RevalidatingStaticFiles(directory=STATIC_DIR, html=True), name="ui")
    return app
