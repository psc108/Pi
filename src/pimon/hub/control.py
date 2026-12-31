"""Dashboard endpoints for managing services on nodes, proxied to each agent.

Enabled per node only when the node has an admin token *and* the hub has
dashboard auth. Every state-changing call needs the X-Pimon-Request header
(a cross-site form or image request cannot set it, so this blocks CSRF against
the browser's cached Basic credentials) and is written to the audit log.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from pimon.catalogue import (
    ITEM_ID_PATTERN,
    Item,
    OptionError,
    check_source,
    load_items,
)
from pimon.catalogue.zim import FILE_PATTERN as ZIM_FILE_PATTERN
from pimon.catalogue.zim import PATH_PATTERN as ZIM_PATH_PATTERN
from pimon.common import ConfigError, read_secret
from pimon.helper.units import UNIT_PATTERN
from pimon.hub.config import HubConfig
from pimon.hub.kiwix import KiwixLibrary
from pimon.hub.poller import NodeState, Poller
from pimon.hub.store import Store
from pimon.hub.unbound import UnboundParseError, UnboundRecords, parse, render

log = logging.getLogger("pimon.hub.control")

CONTROL_TIMEOUT_S = 150.0
CSRF_HEADER = "x-pimon-request"
RECORDS_FILE = "records"
NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"
ServiceName = Annotated[str, Path(pattern=NAME_PATTERN)]
FileId = Annotated[str, Path(pattern=NAME_PATTERN)]
Action = Annotated[str, Path(pattern=r"^[a-z_]{1,32}$")]
OsAction = Annotated[str, Path(pattern=r"^(refresh|upgrade|restart|reboot)$")]
UnitName = Annotated[str, Path(pattern=UNIT_PATTERN)]
UnitAction = Annotated[str, Path(pattern=r"^(restart|reset)$")]


class StressBody(BaseModel):
    areas: list[str] = Field(min_length=1, max_length=4)
    hold_s: int | None = None
    burnin_s: int | None = None
    peer: str | None = Field(default=None, max_length=253)


class OsActionBody(BaseModel):
    units: list[str] | None = Field(default=None, max_length=100)


ApplyMode = Literal["none", "reload", "restart"]


class ActionBody(BaseModel):
    zone: str | None = Field(default=None, max_length=253)


class FileBody(BaseModel):
    content: str = Field(max_length=1024 * 1024)
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    apply: ApplyMode = "reload"


class RecordsBody(BaseModel):
    records: UnboundRecords
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    apply: ApplyMode = "reload"


RadioId = Annotated[str, Path(pattern=r"^[0-9a-f]{12}$")]


class WifiApplyBody(BaseModel):
    roles: dict[Literal["client", "ap", "monitor"], dict[str, Any] | None]
    force: bool = False


class WifiCountryBody(BaseModel):
    country: str = Field(pattern=r"^[A-Z]{2}$")


class WifiProbeBody(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    bssid: str | None = Field(default=None, pattern=r"^[0-9a-f:]{17}$")
    force: bool = False


class KismetStartBody(BaseModel):
    radio: str = Field(pattern=r"^[0-9a-f]{12}$")
    mode: Literal["hop", "band", "lock"] = "hop"
    band: Literal["2.4", "5"] | None = None
    channel: int | None = Field(default=None, ge=1, le=233)


class WToolsBody(BaseModel):
    tools: list[str] = Field(min_length=1, max_length=16)


ItemId = Annotated[str, Path(pattern=ITEM_ID_PATTERN)]


class CatalogueInstallBody(BaseModel):
    # Checked against the item's own definition, which names the bad field.
    options: dict[str, str | int | bool] = Field(default_factory=dict)
    allow_from: str | None = Field(default=None, max_length=64)


class KiwixDownloadBody(BaseModel):
    paths: list[Annotated[str, Field(pattern=ZIM_PATH_PATTERN)]] = Field(
        min_length=1, max_length=20
    )


class KiwixDeleteBody(BaseModel):
    file: str = Field(pattern=ZIM_FILE_PATTERN)
    partial: bool = False


class CaptureStartBody(BaseModel):
    tool: Literal["tcpdump", "tshark"] = "tcpdump"
    radio: str = Field(pattern=r"^[0-9a-f]{12}$")
    channel: int | None = Field(default=None, ge=1, le=233)
    hop: bool = False
    band: Literal["all", "2.4", "5"] = "all"
    dwell_ms: int = Field(default=250, ge=100, le=2000)


class CaptureDeleteBody(BaseModel):
    name: str = Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng|hc22000)$"
    )


class CaptureAnalyzeBody(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng)$")


class CaptureKeyAddBody(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    passphrase: str = Field(min_length=8, max_length=63)


class CaptureKeyRemoveBody(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)


class CaptureOwnedAddBody(BaseModel):
    kind: Literal["mac", "ssid"]
    value: str = Field(min_length=1, max_length=32)
    label: str = Field(default="", max_length=64)


class CaptureOwnedRemoveBody(BaseModel):
    kind: Literal["mac", "ssid"]
    value: str = Field(min_length=1, max_length=32)


class RouterConfigBody(BaseModel):
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=443, ge=1, le=65535)
    ws_path: str = Field(default="/ws", min_length=1, max_length=128)
    user: str = Field(default="admin", min_length=1, max_length=64)
    scope: Literal["admin", "open"] = "admin"
    serial: str = Field(min_length=1, max_length=64)
    agent_id: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=128)


class RouterIndexEnabledBody(BaseModel):
    index: int = Field(ge=1, le=64)
    enabled: bool


class RouterSsidNameBody(BaseModel):
    index: int = Field(ge=1, le=64)
    name: str = Field(min_length=1, max_length=32)


class RouterPassphraseBody(BaseModel):
    index: int = Field(ge=1, le=64)
    passphrase: str = Field(min_length=8, max_length=63)


class RouterPortForwardBody(BaseModel):
    external_port: int = Field(ge=1, le=65535)
    internal_ip: str = Field(min_length=7, max_length=15)
    internal_port: int = Field(ge=1, le=65535)
    protocol: Literal["TCP", "UDP"] = "TCP"
    description: str = Field(default="", max_length=64)


class RouterIndexBody(BaseModel):
    index: int = Field(ge=1, le=1000)


class RouterFirewallSecurityBody(BaseModel):
    synflood: bool | None = None
    portclamping: bool | None = None


class RouterFirewallRuleAddBody(BaseModel):
    chain: int = Field(ge=1, le=64)
    params: dict[str, str] = Field(default_factory=dict)


class RouterFirewallRuleSetBody(BaseModel):
    chain: int = Field(ge=1, le=64)
    index: int = Field(ge=1, le=1000)
    params: dict[str, str] = Field(default_factory=dict)


class RouterFirewallRuleDeleteBody(BaseModel):
    chain: int = Field(ge=1, le=64)
    index: int = Field(ge=1, le=1000)


class RouterBackupRestoreBody(BaseModel):
    file: str = Field(min_length=1, max_length=64)
    apply: bool = False


class RouterMacBody(BaseModel):
    mac: str = Field(min_length=12, max_length=17)


class RouterPauseBody(BaseModel):
    mac: str = Field(min_length=12, max_length=17)
    minutes: int = Field(ge=1, le=7 * 24 * 60)


class RouterScheduleAddBody(BaseModel):
    mac: str = Field(min_length=12, max_length=17)
    days: str = Field(default="", max_length=20)
    start: str = Field(min_length=1, max_length=5)
    end: str = Field(min_length=1, max_length=5)
    label: str = Field(default="", max_length=60)


class RouterScheduleIdBody(BaseModel):
    id: str = Field(min_length=1, max_length=16)


class RouterScheduleEnableBody(BaseModel):
    id: str = Field(min_length=1, max_length=16)
    enabled: bool


class RouterSpeedtestBody(BaseModel):
    down_bytes: int = Field(default=20_000_000, ge=0, le=100_000_000)
    up_bytes: int = Field(default=8_000_000, ge=0, le=100_000_000)


class CaptureInspectBody(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng)$")
    packet: int | None = Field(default=None, ge=1, le=10_000_000)
    offset: int = Field(default=1, ge=1, le=10_000_000)
    limit: int = Field(default=200, ge=1, le=1000)
    filter: str | None = Field(default=None, max_length=200)


def wifi_label(body: WifiApplyBody) -> str:
    """Audit text for a Wi-Fi change: roles and networks, never passphrases."""
    parts = []
    for role, cfg in body.roles.items():
        if cfg is None:
            continue
        if role == "monitor":
            parts.append(f"monitor ch {cfg.get('channel')}")
        else:
            parts.append(f"{role} '{str(cfg.get('ssid', ''))[:32]}'")
    return ("roles: " + ", ".join(parts) if parts else "all roles off")[:200]


class DeployBody(BaseModel):
    target_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


def require_csrf_header(request: Request) -> None:
    if request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(status_code=403, detail=f"missing {CSRF_HEADER} header")


def _message(detail: Any) -> str:
    if isinstance(detail, dict):
        return str(detail.get("message") or detail)
    return str(detail)


class AgentControl:
    def __init__(self, cfg: HubConfig, poller: Poller) -> None:
        self.cfg = cfg
        self.poller = poller

    def node(self, name: str) -> NodeState:
        state = self.poller.nodes.get(name)
        if state is None:
            raise HTTPException(status_code=404, detail=f"unknown node {name!r}")
        if not self.cfg.control_enabled(state.config):
            raise HTTPException(
                status_code=404,
                detail=(
                    f"service control is not enabled for {name}: set admin_token_file "
                    "on the node and 'auth' in hub.yaml"
                ),
            )
        return state

    async def call(
        self,
        state: NodeState,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        node = state.config
        try:
            if state.admin_token is None:
                assert node.admin_token_file is not None
                state.admin_token = await asyncio.to_thread(
                    read_secret, node.admin_token_file
                )
            resp = await self.poller.client(node).request(
                method,
                f"/api/v1{path}",
                json=body,
                headers={**(headers or {}),
                         "Authorization": f"Bearer {state.admin_token}"},
                timeout=CONTROL_TIMEOUT_S,
            )  # fmt: skip
        except ConfigError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"agent unreachable: {type(exc).__name__}: {exc}".rstrip(": "),
            ) from exc

        if resp.status_code == 401:
            state.admin_token = None  # re-read next time in case it was rotated
            raise HTTPException(
                status_code=502, detail="agent rejected the admin token"
            )
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if resp.is_error:
            detail = payload.get("detail") if isinstance(payload, dict) else None
            if resp.status_code == 404 and not isinstance(detail, dict):
                detail = (
                    "agent has no control API: set admin_token_file in its agent.yaml "
                    "(install.sh --enable-control) and restart pimon-agent"
                )
            raise HTTPException(
                status_code=resp.status_code,
                detail=detail or f"agent returned HTTP {resp.status_code}",
            )
        return payload

    async def download(
        self, state: NodeState, path: str, filename: str, media_type: str
    ) -> StreamingResponse:
        """Stream a file from the agent to the browser without buffering it in
        the hub — for capture pcaps, which the JSON `call` cannot carry."""
        node = state.config
        if state.admin_token is None:
            assert node.admin_token_file is not None
            state.admin_token = await asyncio.to_thread(
                read_secret, node.admin_token_file
            )
        client = self.poller.client(node)
        headers = {"Authorization": f"Bearer {state.admin_token}"}
        cm = client.stream(
            "GET", f"/api/v1{path}", headers=headers, timeout=CONTROL_TIMEOUT_S
        )
        try:
            resp = await cm.__aenter__()
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502, detail=f"agent unreachable: {type(exc).__name__}"
            ) from exc
        if resp.status_code != 200:
            await cm.__aexit__(None, None, None)
            if resp.status_code == 401:
                state.admin_token = None
            raise HTTPException(
                status_code=resp.status_code if resp.status_code != 401 else 502,
                detail=f"agent returned HTTP {resp.status_code}",
            )

        async def body() -> Any:
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                await cm.__aexit__(None, None, None)

        return StreamingResponse(
            body(),
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )


def create_router(
    cfg: HubConfig,
    poller: Poller,
    store: Store,
    control: AgentControl | None = None,
    assessments: Any = None,
    catalogue: dict[str, Item] | None = None,
    kiwix: KiwixLibrary | None = None,
) -> APIRouter:
    """`assessments` (pimon.hub.assess.Assessments) records every finished
    stress run the dashboard sees and follows runs started from it."""
    control = control or AgentControl(cfg, poller)
    router = APIRouter(prefix="/api")
    # Read once: the files only change with a deploy, which restarts the hub.
    items = load_items() if catalogue is None else catalogue
    kiwix_library = kiwix or KiwixLibrary()
    mutating = [Depends(require_csrf_header)]

    async def audited(
        request: Request,
        node: str,
        service: str,
        action: str,
        state: NodeState,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> Any:
        user = request.scope.get("pimon.user")
        try:
            result = await control.call(state, method, path, body)
        except HTTPException as exc:
            log.warning(
                "%s: %s %s on %s failed: %s",
                user,
                action,
                service,
                node,
                _message(exc.detail),
            )
            await asyncio.to_thread(
                store.audit_write,
                user,
                node,
                service,
                action,
                False,
                _message(exc.detail),
            )
            raise
        log.info("%s: %s %s on %s ok", user, action, service, node)
        summary = "ok"
        if isinstance(result, dict) and "sha256" in result:
            prev = str(result.get("previous_sha256"))[:12]
            summary = f"sha256 {result['sha256'][:12]} (was {prev})"
        await asyncio.to_thread(
            store.audit_write, user, node, service, action, True, summary
        )
        return result

    @router.get("/nodes/{name}/services")
    async def list_services(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/services")

    @router.get("/nodes/{name}/services/{service}")
    async def describe(name: str, service: ServiceName) -> Any:
        return await control.call(control.node(name), "GET", f"/services/{service}")

    @router.post(
        "/nodes/{name}/services/{service}/actions/{action}", dependencies=mutating
    )
    async def action(
        request: Request,
        name: str,
        service: ServiceName,
        action: Action,
        body: ActionBody | None = None,
    ) -> Any:
        state = control.node(name)
        payload = {"zone": body.zone} if body and body.zone else None
        label = f"{action} {body.zone}" if body and body.zone else action
        return await audited(
            request,
            name,
            service,
            label,
            state,
            "POST",
            f"/services/{service}/actions/{action}",
            payload,
        )

    @router.get("/nodes/{name}/services/{service}/files/{file_id}")
    async def read_file(name: str, service: ServiceName, file_id: FileId) -> Any:
        return await control.call(
            control.node(name), "GET", f"/services/{service}/files/{file_id}"
        )

    @router.put(
        "/nodes/{name}/services/{service}/files/{file_id}", dependencies=mutating
    )
    async def write_file(
        request: Request,
        name: str,
        service: ServiceName,
        file_id: FileId,
        body: FileBody,
    ) -> Any:
        state = control.node(name)
        return await audited(
            request,
            name,
            service,
            f"edit {file_id} ({body.apply})",
            state,
            "PUT",
            f"/services/{service}/files/{file_id}",
            body.model_dump(),
        )

    @router.get("/nodes/{name}/services/{service}/unbound-records")
    async def read_records(name: str, service: ServiceName) -> Any:
        state = control.node(name)
        f = await control.call(
            state, "GET", f"/services/{service}/files/{RECORDS_FILE}"
        )
        try:
            records = parse(f["content"])
        except UnboundParseError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "unparseable",
                    "message": (
                        f"{f['path']} {exc} — it was edited by hand. Fix it in the raw "
                        "editor, or clear it there to start the Records editor afresh."
                    ),
                    "line": exc.line,
                },
            ) from exc
        return {
            "path": f["path"],
            "exists": f["exists"],
            "sha256": f["sha256"],
            "records": records.model_dump(),
        }

    @router.put(
        "/nodes/{name}/services/{service}/unbound-records", dependencies=mutating
    )
    async def write_records(
        request: Request, name: str, service: ServiceName, body: RecordsBody
    ) -> Any:
        state = control.node(name)
        payload = {
            "content": render(body.records),
            "expected_sha256": body.expected_sha256,
            "apply": body.apply,
        }
        result = await audited(
            request,
            name,
            service,
            f"edit records ({body.apply})",
            state,
            "PUT",
            f"/services/{service}/files/{RECORDS_FILE}",
            payload,
        )
        return {**result, "records": body.records.model_dump()}

    @router.get("/nodes/{name}/deploy")
    async def deploy_status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/deploy")

    @router.post("/nodes/{name}/deploy/check", dependencies=mutating)
    async def deploy_check(name: str) -> Any:
        return await control.call(control.node(name), "POST", "/deploy/check")

    @router.post("/nodes/{name}/deploy/start", dependencies=mutating)
    async def deploy_start(request: Request, name: str, body: DeployBody) -> Any:
        state = control.node(name)
        return await audited(
            request,
            name,
            "pimon",
            f"deploy {body.target_sha[:12]}",
            state,
            "POST",
            "/deploy/start",
            body.model_dump(),
        )

    @router.get("/nodes/{name}/stress")
    async def stress_status(name: str) -> Any:
        st = await control.call(control.node(name), "GET", "/stress")
        if assessments is not None:
            await asyncio.to_thread(assessments.record, name, st)
        return st

    @router.post("/nodes/{name}/stress/start", dependencies=mutating)
    async def stress_start(request: Request, name: str, body: StressBody) -> Any:
        state = control.node(name)
        label = "start " + ",".join(body.areas)
        if body.burnin_s:
            label += f" + burn-in {round(body.burnin_s / 60, 1):g}m"
        if assessments is not None:
            assessments.watch(name)
        return await audited(
            request,
            name,
            "stress",
            label,
            state,
            "POST",
            "/stress/start",
            body.model_dump(exclude_none=True),
        )

    @router.post("/nodes/{name}/stress/stop", dependencies=mutating)
    async def stress_stop(request: Request, name: str) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "stress", "stop", state, "POST", "/stress/stop", None
        )

    @router.get("/nodes/{name}/wifi")
    async def wifi_status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/wifi")

    @router.post("/nodes/{name}/wifi/radios/{radio}/scan", dependencies=mutating)
    async def wifi_scan(name: str, radio: RadioId) -> Any:
        return await control.call(
            control.node(name), "POST", f"/wifi/radios/{radio}/scan"
        )

    @router.post("/nodes/{name}/wifi/radios/{radio}/survey", dependencies=mutating)
    async def wifi_survey(
        name: str, radio: RadioId, passes: int = Query(3, ge=1, le=6)
    ) -> Any:
        return await control.call(
            control.node(name), "POST", f"/wifi/radios/{radio}/survey?passes={passes}"
        )

    @router.post("/nodes/{name}/wifi/radios/{radio}/probe", dependencies=mutating)
    async def wifi_probe(
        request: Request, name: str, radio: RadioId, body: WifiProbeBody
    ) -> Any:
        # Active: joins an open network to identify a device. Audited.
        state = control.node(name)
        return await audited(
            request, name, f"wifi {radio}",
            f"active probe of open network {body.ssid}", state,
            "POST", f"/wifi/radios/{radio}/probe", body.model_dump(),
        )  # fmt: skip

    @router.put("/nodes/{name}/wifi/radios/{radio}", dependencies=mutating)
    async def wifi_apply(
        request: Request, name: str, radio: RadioId, body: WifiApplyBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request,
            name,
            f"wifi {radio}",
            wifi_label(body),
            state,
            "PUT",
            f"/wifi/radios/{radio}",
            body.model_dump(),
        )

    @router.put("/nodes/{name}/wifi/country", dependencies=mutating)
    async def wifi_country(request: Request, name: str, body: WifiCountryBody) -> Any:
        state = control.node(name)
        return await audited(
            request,
            name,
            "wifi",
            f"country {body.country}",
            state,
            "PUT",
            "/wifi/country",
            body.model_dump(),
        )

    @router.get("/nodes/{name}/kismet")
    async def kismet_status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/kismet")

    @router.post("/nodes/{name}/kismet/start", dependencies=mutating)
    async def kismet_start(request: Request, name: str, body: KismetStartBody) -> Any:
        state = control.node(name)
        label = f"start {body.mode} on {body.radio}"
        return await audited(
            request,
            name,
            "kismet",
            label,
            state,
            "POST",
            "/kismet/start",
            body.model_dump(exclude_none=True),
        )

    @router.post("/nodes/{name}/kismet/stop", dependencies=mutating)
    async def kismet_stop(request: Request, name: str) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "kismet", "stop", state, "POST", "/kismet/stop", None
        )

    @router.post("/nodes/{name}/kismet/install", dependencies=mutating)
    async def kismet_install(request: Request, name: str) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "kismet", "install", state, "POST", "/kismet/install", None
        )

    @router.get("/nodes/{name}/kismet/graph")
    async def kismet_graph(name: str) -> Any:
        # Admin-gated as a GET (see hub/auth); the live map is polled, so a GET
        # avoids a CSRF header on every refresh.
        return await control.call(control.node(name), "GET", "/kismet/graph")

    def catalogue_item(item_id: str) -> Item:
        if item_id not in items:
            raise HTTPException(
                status_code=404, detail=f"no catalogue item {item_id!r}"
            )
        return items[item_id]

    @router.get("/catalogue")
    async def catalogue_list() -> Any:
        return {"items": [i.model_dump() for i in items.values()]}

    @router.get("/nodes/{name}/catalogue")
    async def catalogue_status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/catalogue")

    @router.post("/nodes/{name}/catalogue/{item}/install", dependencies=mutating)
    async def catalogue_install(
        request: Request, name: str, item: ItemId, body: CatalogueInstallBody
    ) -> Any:
        state = control.node(name)
        found = catalogue_item(item)
        try:
            options = found.check_options(body.options)
            source = check_source(body.allow_from) if body.allow_from else None
        except OptionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # Options may hold passwords, so they stay out of the audit log.
        return await audited(
            request, name, "catalogue", f"install {item} {found.version}", state,
            "POST", f"/catalogue/{item}/install",
            {"revision": found.revision, "options": options, "allow_from": source},
        )  # fmt: skip

    @router.post("/nodes/{name}/catalogue/{item}/remove", dependencies=mutating)
    async def catalogue_remove(request: Request, name: str, item: ItemId) -> Any:
        state = control.node(name)
        found = catalogue_item(item)
        return await audited(
            request, name, "catalogue", f"remove {item}", state,
            "POST", f"/catalogue/{item}/remove", {"revision": found.revision},
        )  # fmt: skip

    # ------------------------------------------------------------ kiwix

    @router.get("/kiwix/library")
    async def kiwix_library_list(refresh: bool = False) -> Any:
        fetched, entries = await kiwix_library.entries(refresh)
        return {"fetched": fetched, "entries": entries}

    @router.get("/nodes/{name}/kiwix")
    async def kiwix_status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/kiwix")

    @router.post("/nodes/{name}/kiwix/download", dependencies=mutating)
    async def kiwix_download(
        request: Request, name: str, body: KiwixDownloadBody
    ) -> Any:
        state = control.node(name)
        # Only files Kiwix lists now: the node fetches from Kiwix alone anyway.
        found = await kiwix_library.find(body.paths)
        label = "download " + ", ".join(e["path"].rsplit("/", 1)[1] for e in found)
        return await audited(
            request, name, "kiwix", label[:200], state, "POST", "/kiwix/download",
            {"paths": body.paths},
        )  # fmt: skip

    @router.post("/nodes/{name}/kiwix/cancel", dependencies=mutating)
    async def kiwix_cancel(request: Request, name: str) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "kiwix", "stop download", state, "POST", "/kiwix/cancel",
            None,
        )  # fmt: skip

    @router.post("/nodes/{name}/kiwix/delete", dependencies=mutating)
    async def kiwix_delete(request: Request, name: str, body: KiwixDeleteBody) -> Any:
        state = control.node(name)
        what = f"delete {'partial ' if body.partial else ''}{body.file}"
        return await audited(
            request, name, "kiwix", what, state, "POST", "/kiwix/delete",
            body.model_dump(),
        )  # fmt: skip

    @router.get("/nodes/{name}/wtools")
    async def wtools_status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/wtools")

    @router.post("/nodes/{name}/wtools/{action}", dependencies=mutating)
    async def wtools_manage(
        request: Request, name: str, action: Literal["install", "remove"],
        body: WToolsBody,
    ) -> Any:  # fmt: skip
        state = control.node(name)
        label = f"{action} {', '.join(body.tools)}"[:200]
        return await audited(
            request, name, "wtools", label, state, "POST",
            f"/wtools/{action}", {"tools": body.tools},
        )  # fmt: skip

    @router.get("/nodes/{name}/capture")
    async def capture_status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/capture")

    @router.post("/nodes/{name}/capture/start", dependencies=mutating)
    async def capture_start(request: Request, name: str, body: CaptureStartBody) -> Any:
        state = control.node(name)
        where = f"hop {body.band}" if body.hop else f"ch {body.channel}"
        label = f"{body.tool} on {body.radio} {where}"
        return await audited(
            request, name, "capture", label, state, "POST", "/capture/start",
            body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/capture/stop", dependencies=mutating)
    async def capture_stop(request: Request, name: str) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "capture", "stop", state, "POST", "/capture/stop", None
        )

    @router.post("/nodes/{name}/capture/delete", dependencies=mutating)
    async def capture_delete(
        request: Request, name: str, body: CaptureDeleteBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "capture", f"delete {body.name}", state, "POST",
            "/capture/delete", {"name": body.name},
        )  # fmt: skip

    @router.post("/nodes/{name}/capture/analyze", dependencies=mutating)
    async def capture_analyze(
        request: Request, name: str, body: CaptureAnalyzeBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "capture", f"analyze {body.name}", state, "POST",
            "/capture/analyze", {"name": body.name},
        )  # fmt: skip

    @router.post("/nodes/{name}/capture/graph", dependencies=mutating)
    async def capture_graph(
        request: Request, name: str, body: CaptureAnalyzeBody
    ) -> Any:
        # Read-only on the capture; admin + CSRF (addresses are sensitive), not
        # audited (opening the map is a read, not a change).
        return await control.call(
            control.node(name), "POST", "/capture/graph", {"name": body.name}
        )

    @router.post("/nodes/{name}/capture/devices", dependencies=mutating)
    async def capture_devices(
        request: Request, name: str, body: CaptureAnalyzeBody
    ) -> Any:
        return await control.call(
            control.node(name), "POST", "/capture/devices", {"name": body.name}
        )

    @router.post("/nodes/{name}/capture/auth", dependencies=mutating)
    async def capture_auth(
        request: Request, name: str, body: CaptureAnalyzeBody
    ) -> Any:
        return await control.call(
            control.node(name), "POST", "/capture/auth", {"name": body.name}
        )

    @router.get("/nodes/{name}/capture/owned")
    async def capture_owned(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/capture/owned")

    @router.post("/nodes/{name}/capture/owned", dependencies=mutating)
    async def capture_owned_add(
        request: Request, name: str, body: CaptureOwnedAddBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "capture", f"mark owned {body.kind} {body.value}", state,
            "POST", "/capture/owned", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/capture/owned/remove", dependencies=mutating)
    async def capture_owned_remove(
        request: Request, name: str, body: CaptureOwnedRemoveBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "capture", f"unmark owned {body.kind} {body.value}", state,
            "POST", "/capture/owned/remove", body.model_dump(),
        )  # fmt: skip

    # ------------------------------------------------------------- router (USP)
    @router.get("/nodes/{name}/router")
    async def router_status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/router")

    @router.get("/nodes/{name}/router/config")
    async def router_config(name: str) -> Any:
        # Admin-gated GET (see hub/auth); never returns the password.
        return await control.call(control.node(name), "GET", "/router/config")

    @router.post("/nodes/{name}/router/config", dependencies=mutating)
    async def router_config_set(
        request: Request, name: str, body: RouterConfigBody
    ) -> Any:
        state = control.node(name)
        # The password is in the body but never written to the audit log.
        return await audited(
            request, name, "router", f"configure router {body.host}", state,
            "POST", "/router/config", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/config/clear", dependencies=mutating)
    async def router_config_clear(request: Request, name: str) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router", "forget router", state,
            "POST", "/router/config/clear", None,
        )  # fmt: skip

    @router.get("/nodes/{name}/router/clients")
    async def router_clients(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/router/clients")

    @router.get("/nodes/{name}/router/wifi")
    async def router_wifi(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/router/wifi")

    @router.get("/nodes/{name}/router/portmappings")
    async def router_portmappings(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/router/portmappings")

    @router.post("/nodes/{name}/router/reboot", dependencies=mutating)
    async def router_reboot(request: Request, name: str) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router", "reboot router", state,
            "POST", "/router/reboot", None,
        )  # fmt: skip

    @router.post("/nodes/{name}/router/ssid", dependencies=mutating)
    async def router_ssid(
        request: Request, name: str, body: RouterIndexEnabledBody
    ) -> Any:
        state = control.node(name)
        verb = "enable" if body.enabled else "disable"
        return await audited(
            request, name, "router", f"{verb} SSID {body.index}", state,
            "POST", "/router/ssid", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/radio", dependencies=mutating)
    async def router_radio(
        request: Request, name: str, body: RouterIndexEnabledBody
    ) -> Any:
        state = control.node(name)
        verb = "enable" if body.enabled else "disable"
        return await audited(
            request, name, "router", f"{verb} radio {body.index}", state,
            "POST", "/router/radio", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/ssid-name", dependencies=mutating)
    async def router_ssid_name(
        request: Request, name: str, body: RouterSsidNameBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router", f"rename SSID {body.index} to {body.name}", state,
            "POST", "/router/ssid-name", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/passphrase", dependencies=mutating)
    async def router_passphrase(
        request: Request, name: str, body: RouterPassphraseBody
    ) -> Any:
        state = control.node(name)
        # The passphrase is in the body but never written to the audit log.
        return await audited(
            request, name, "router", f"change Wi-Fi passphrase (AP {body.index})",
            state, "POST", "/router/passphrase", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/portmapping", dependencies=mutating)
    async def router_pf_add(
        request: Request, name: str, body: RouterPortForwardBody
    ) -> Any:
        state = control.node(name)
        desc = (
            f"add port-forward {body.external_port} -> "
            f"{body.internal_ip}:{body.internal_port}/{body.protocol}"
        )
        return await audited(
            request, name, "router", desc, state,
            "POST", "/router/portmapping", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/portmapping/delete", dependencies=mutating)
    async def router_pf_delete(
        request: Request, name: str, body: RouterIndexBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router", f"remove port-forward {body.index}", state,
            "POST", "/router/portmapping/delete", body.model_dump(),
        )  # fmt: skip

    @router.get("/nodes/{name}/router/firewall")
    async def router_firewall(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/router/firewall")

    @router.post("/nodes/{name}/router/firewall/security", dependencies=mutating)
    async def router_fw_security(
        request: Request, name: str, body: RouterFirewallSecurityBody
    ) -> Any:
        state = control.node(name)
        bits = [k for k, v in body.model_dump().items() if v is not None]
        return await audited(
            request, name, "router", f"firewall security: {', '.join(bits) or 'none'}",
            state, "POST", "/router/firewall/security", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/firewall/rule", dependencies=mutating)
    async def router_fw_rule_add(
        request: Request, name: str, body: RouterFirewallRuleAddBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router",
            f"add firewall rule to chain {body.chain}", state,
            "POST", "/router/firewall/rule", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/firewall/rule/set", dependencies=mutating)
    async def router_fw_rule_set(
        request: Request, name: str, body: RouterFirewallRuleSetBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router",
            f"edit firewall rule {body.chain}#{body.index}", state,
            "POST", "/router/firewall/rule/set", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/firewall/rule/delete", dependencies=mutating)
    async def router_fw_rule_delete(
        request: Request, name: str, body: RouterFirewallRuleDeleteBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router",
            f"delete firewall rule {body.chain}#{body.index}", state,
            "POST", "/router/firewall/rule/delete", body.model_dump(),
        )  # fmt: skip

    @router.get("/nodes/{name}/router/backups")
    async def router_backups(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/router/backups")

    @router.post("/nodes/{name}/router/backups", dependencies=mutating)
    async def router_backup_create(request: Request, name: str) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router", "create config snapshot", state,
            "POST", "/router/backups", None,
        )  # fmt: skip

    @router.post("/nodes/{name}/router/backups/restore-firewall", dependencies=mutating)
    async def router_backup_restore_fw(
        request: Request, name: str, body: RouterBackupRestoreBody
    ) -> Any:
        state = control.node(name)
        verb = "apply" if body.apply else "preview"
        return await audited(
            request, name, "router",
            f"{verb} firewall restore from {body.file}", state,
            "POST", "/router/backups/restore-firewall", body.model_dump(),
        )  # fmt: skip

    @router.get("/nodes/{name}/router/blocks")
    async def router_blocks(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/router/blocks")

    @router.post("/nodes/{name}/router/block", dependencies=mutating)
    async def router_block(request: Request, name: str, body: RouterMacBody) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router", f"block device {body.mac}", state,
            "POST", "/router/block", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/unblock", dependencies=mutating)
    async def router_unblock(request: Request, name: str, body: RouterMacBody) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router", f"unblock device {body.mac}", state,
            "POST", "/router/unblock", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/reconcile", dependencies=mutating)
    async def router_reconcile(request: Request, name: str) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router", "re-apply device blocks", state,
            "POST", "/router/reconcile", None,
        )  # fmt: skip

    @router.post("/nodes/{name}/router/pause", dependencies=mutating)
    async def router_pause(request: Request, name: str, body: RouterPauseBody) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router",
            f"pause device {body.mac} for {body.minutes} min", state,
            "POST", "/router/pause", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/schedule", dependencies=mutating)
    async def router_schedule_add(
        request: Request, name: str, body: RouterScheduleAddBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router",
            f"add access schedule for {body.mac}", state,
            "POST", "/router/schedule", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/schedule/delete", dependencies=mutating)
    async def router_schedule_delete(
        request: Request, name: str, body: RouterScheduleIdBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "router", f"delete access schedule {body.id}", state,
            "POST", "/router/schedule/delete", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/schedule/enable", dependencies=mutating)
    async def router_schedule_enable(
        request: Request, name: str, body: RouterScheduleEnableBody
    ) -> Any:
        state = control.node(name)
        verb = "enable" if body.enabled else "disable"
        return await audited(
            request, name, "router", f"{verb} access schedule {body.id}", state,
            "POST", "/router/schedule/enable", body.model_dump(),
        )  # fmt: skip

    @router.post("/nodes/{name}/router/speedtest", dependencies=mutating)
    async def router_speedtest(
        request: Request, name: str, body: RouterSpeedtestBody
    ) -> Any:
        state = control.node(name)
        result = await audited(
            request, name, "router", "run internet speed test", state,
            "POST", "/router/speedtest", body.model_dump(),
        )  # fmt: skip
        # Record the run for trend history (best-effort; never fail the call).
        if isinstance(result, dict):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    store.speedtest_write, name, result.get("ts") or time.time(), result
                )
        return result

    @router.get("/nodes/{name}/capture/keys")
    async def capture_keys(name: str) -> Any:
        # Admin-gated as a GET (see hub/auth); returns SSIDs only, never keys.
        return await control.call(control.node(name), "GET", "/capture/keys")

    @router.post("/nodes/{name}/capture/keys", dependencies=mutating)
    async def capture_keys_add(
        request: Request, name: str, body: CaptureKeyAddBody
    ) -> Any:
        # Audit records the SSID, never the passphrase.
        state = control.node(name)
        return await audited(
            request, name, "capture", f"add decryption key for {body.ssid}", state,
            "POST", "/capture/keys",
            {"ssid": body.ssid, "passphrase": body.passphrase},
        )  # fmt: skip

    @router.post("/nodes/{name}/capture/keys/remove", dependencies=mutating)
    async def capture_keys_remove(
        request: Request, name: str, body: CaptureKeyRemoveBody
    ) -> Any:
        state = control.node(name)
        return await audited(
            request, name, "capture", f"remove decryption key for {body.ssid}", state,
            "POST", "/capture/keys/remove", {"ssid": body.ssid},
        )  # fmt: skip

    @router.post("/nodes/{name}/capture/inspect", dependencies=mutating)
    async def capture_inspect(
        request: Request, name: str, body: CaptureInspectBody
    ) -> Any:
        # Read-only on the capture, so not audited (a packet click would spam
        # the log); still admin + CSRF, since packet contents are sensitive.
        return await control.call(
            control.node(name),
            "POST",
            "/capture/inspect",
            body.model_dump(),
        )

    @router.get("/nodes/{name}/capture/files/{fname}")
    async def capture_file(
        name: str,
        fname: Annotated[
            str,
            Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng|hc22000)$"),
        ],
    ) -> Any:
        return await control.download(
            control.node(name), f"/capture/files/{fname}", fname,
            "application/octet-stream",
        )  # fmt: skip

    @router.get("/nodes/{name}/os")
    async def os_status(name: str) -> Any:
        return await control.call(control.node(name), "GET", "/os")

    @router.post("/nodes/{name}/os/actions/{action}", dependencies=mutating)
    async def os_action(
        request: Request, name: str, action: OsAction, body: OsActionBody | None = None
    ) -> Any:
        state = control.node(name)
        label = action
        payload = None
        if action == "restart":
            units = (body.units if body else None) or []
            label = "restart " + ", ".join(u.removesuffix(".service") for u in units)
            payload = {"units": units}
        return await audited(
            request,
            name,
            "os",
            label[:200],
            state,
            "POST",
            f"/os/actions/{action}",
            payload,
        )

    # Failed systemd units. The unit name can hold "@" and "\\" (escaped
    # paths), so it is re-quoted for the agent's URL.

    @router.get("/nodes/{name}/units/{unit}")
    async def unit_inspect(name: str, unit: UnitName) -> Any:
        return await control.call(
            control.node(name), "GET", f"/units/{quote(unit, safe='@:')}"
        )

    @router.post("/nodes/{name}/units/{unit}/{action}", dependencies=mutating)
    async def unit_action(
        request: Request, name: str, unit: UnitName, action: UnitAction
    ) -> Any:
        state = control.node(name)
        return await audited(
            request,
            name,
            "units",
            f"{'restart' if action == 'restart' else 'clear'} {unit}"[:200],
            state,
            "POST",
            f"/units/{quote(unit, safe='@:')}/{action}",
            None,
        )

    @router.get("/audit")
    async def audit(
        node: str | None = None,
        service: str | None = None,
        limit: int = Query(50, ge=1, le=200),
    ) -> Any:
        rows = await asyncio.to_thread(store.audit_list, node, service, limit)
        return {"entries": rows}

    return router
