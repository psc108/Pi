from __future__ import annotations

import logging
import pathlib
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal, Protocol

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from pimon import __version__
from pimon.agent import speedtest
from pimon.agent.collectors import Sampler
from pimon.catalogue import ITEM_ID_PATTERN
from pimon.catalogue.zim import FILE_PATTERN as ZIM_FILE_PATTERN
from pimon.catalogue.zim import PATH_PATTERN as ZIM_PATH_PATTERN
from pimon.helper.protocol import ERROR_STATUS, HelperError
from pimon.helper.units import UNIT_PATTERN

log = logging.getLogger("pimon.agent.control")
_bearer = HTTPBearer(auto_error=False)

NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"
ServiceName = Annotated[str, Path(pattern=NAME_PATTERN)]
FileId = Annotated[str, Path(pattern=NAME_PATTERN)]
Action = Annotated[str, Path(pattern=r"^[a-z_]{1,32}$")]
_PCAP_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng|hc22000)$"
_CAPTURE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng)$"


class HelperLike(Protocol):
    def call(self, request: dict[str, Any]) -> Any: ...


class ActionRequest(BaseModel):
    zone: str | None = Field(default=None, max_length=253)


OsAction = Annotated[str, Path(pattern=r"^(refresh|upgrade|restart|reboot)$")]
UnitName = Annotated[str, Path(pattern=UNIT_PATTERN)]
UnitAction = Annotated[str, Path(pattern=r"^(restart|reset)$")]


class OsActionRequest(BaseModel):
    units: list[str] | None = Field(default=None, max_length=100)


class StressRequest(BaseModel):
    areas: list[str] = Field(min_length=1, max_length=4)
    hold_s: int | None = None
    burnin_s: int | None = None
    peer: str | None = Field(default=None, max_length=253)


class ImageSource(BaseModel):
    """Where the helper downloads the image: the hub that sent this request,
    on its own port, with a one-time ticket."""

    scheme: Literal["http", "https"] = "http"
    port: int = Field(ge=1, le=65535)
    image_id: int = Field(ge=1)
    ticket: str = Field(pattern=r"^[A-Za-z0-9_-]{32,128}$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    download_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    image_size: int = Field(gt=0)
    compression: Literal["xz", "gz", "none"]


class ImageStartRequest(BaseModel):
    disk: str = Field(pattern=r"^/dev/[A-Za-z0-9/_-]{1,60}$")
    disk_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    image_name: str = Field(default="", max_length=200)
    source: ImageSource
    init_format: Literal["cloudinit-rpi", "systemd"] | None = None
    customise: dict[str, Any] | None = None


RadioId = Annotated[str, Path(pattern=r"^[0-9a-f]{12}$")]


class WifiApplyRequest(BaseModel):
    # Role settings are checked in full by the helper, against the radio.
    roles: dict[Literal["client", "ap", "monitor"], dict[str, Any] | None]
    force: bool = False


class WifiCountryRequest(BaseModel):
    country: str = Field(pattern=r"^[A-Z]{2}$")


class WifiProbeRequest(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    bssid: str | None = Field(default=None, pattern=r"^[0-9a-f:]{17}$")
    force: bool = False


class KismetStartRequest(BaseModel):
    radio: str = Field(pattern=r"^[0-9a-f]{12}$")
    mode: Literal["hop", "band", "lock"] = "hop"
    band: Literal["2.4", "5"] | None = None
    channel: int | None = Field(default=None, ge=1, le=233)


class WToolsRequest(BaseModel):
    tools: list[str] = Field(min_length=1, max_length=16)


ItemId = Annotated[str, Path(pattern=ITEM_ID_PATTERN)]


class KiwixDownloadRequest(BaseModel):
    # Paths at Kiwix; the helper checks each one again.
    paths: list[Annotated[str, Field(pattern=ZIM_PATH_PATTERN)]] = Field(
        min_length=1, max_length=20
    )


class KiwixDeleteRequest(BaseModel):
    file: str = Field(pattern=ZIM_FILE_PATTERN)
    partial: bool = False


class CatalogueRequest(BaseModel):
    """Install or remove; the helper checks the options against its own copy
    of the item, which must be at `revision`."""

    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    options: dict[str, str | int | bool] = Field(default_factory=dict)
    allow_from: str | None = Field(default=None, max_length=64)


class CaptureStartRequest(BaseModel):
    tool: Literal["tcpdump", "tshark"] = "tcpdump"
    radio: str = Field(pattern=r"^[0-9a-f]{12}$")
    channel: int | None = Field(default=None, ge=1, le=233)
    hop: bool = False
    band: Literal["all", "2.4", "5"] = "all"
    dwell_ms: int = Field(default=250, ge=100, le=2000)


class CaptureDeleteRequest(BaseModel):
    name: str = Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng|hc22000)$"
    )


class CaptureAnalyzeRequest(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng)$")


class CaptureKeyAddRequest(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    passphrase: str = Field(min_length=8, max_length=63)


class CaptureKeyRemoveRequest(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)


class CaptureOwnedAddRequest(BaseModel):
    kind: Literal["mac", "ssid"]
    value: str = Field(min_length=1, max_length=32)
    label: str = Field(default="", max_length=64)


class CaptureOwnedRemoveRequest(BaseModel):
    kind: Literal["mac", "ssid"]
    value: str = Field(min_length=1, max_length=32)


class RouterConfigRequest(BaseModel):
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=443, ge=1, le=65535)
    ws_path: str = Field(default="/ws", min_length=1, max_length=128)
    user: str = Field(default="admin", min_length=1, max_length=64)
    scope: Literal["admin", "open"] = "admin"
    serial: str = Field(min_length=1, max_length=64)
    agent_id: str = Field(default="", max_length=128)
    # Optional on update: blank keeps the stored password.
    password: str = Field(default="", max_length=128)


class RouterIndexEnabledRequest(BaseModel):
    index: int = Field(ge=1, le=64)
    enabled: bool


class RouterSsidNameRequest(BaseModel):
    index: int = Field(ge=1, le=64)
    name: str = Field(min_length=1, max_length=32)


class RouterPassphraseRequest(BaseModel):
    index: int = Field(ge=1, le=64)
    passphrase: str = Field(min_length=8, max_length=63)


class RouterPortForwardRequest(BaseModel):
    external_port: int = Field(ge=1, le=65535)
    internal_ip: str = Field(min_length=7, max_length=15)
    internal_port: int = Field(ge=1, le=65535)
    protocol: Literal["TCP", "UDP"] = "TCP"
    description: str = Field(default="", max_length=64)


class RouterIndexRequest(BaseModel):
    index: int = Field(ge=1, le=1000)


class RouterFirewallSecurityRequest(BaseModel):
    synflood: bool | None = None
    portclamping: bool | None = None


class RouterFirewallRuleAddRequest(BaseModel):
    chain: int = Field(ge=1, le=64)
    params: dict[str, str] = Field(default_factory=dict)


class RouterFirewallRuleSetRequest(BaseModel):
    chain: int = Field(ge=1, le=64)
    index: int = Field(ge=1, le=1000)
    params: dict[str, str] = Field(default_factory=dict)


class RouterFirewallRuleDeleteRequest(BaseModel):
    chain: int = Field(ge=1, le=64)
    index: int = Field(ge=1, le=1000)


class RouterBackupRestoreRequest(BaseModel):
    file: str = Field(min_length=1, max_length=64)
    apply: bool = False


class RouterMacRequest(BaseModel):
    mac: str = Field(min_length=12, max_length=17)


class RouterPauseRequest(BaseModel):
    mac: str = Field(min_length=12, max_length=17)
    minutes: int = Field(ge=1, le=7 * 24 * 60)


class RouterScheduleAddRequest(BaseModel):
    mac: str = Field(min_length=12, max_length=17)
    days: str = Field(default="", max_length=20)
    start: str = Field(min_length=1, max_length=5)
    end: str = Field(min_length=1, max_length=5)
    label: str = Field(default="", max_length=60)


class RouterScheduleIdRequest(BaseModel):
    id: str = Field(min_length=1, max_length=16)


class RouterScheduleEnableRequest(BaseModel):
    id: str = Field(min_length=1, max_length=16)
    enabled: bool


class RouterSpeedtestRequest(BaseModel):
    down_bytes: int = Field(default=speedtest.DEFAULT_DOWN_BYTES, ge=0)
    up_bytes: int = Field(default=speedtest.DEFAULT_UP_BYTES, ge=0)


class CaptureInspectRequest(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(pcap|pcapng)$")
    packet: int | None = Field(default=None, ge=1, le=10_000_000)
    offset: int = Field(default=1, ge=1, le=10_000_000)
    limit: int = Field(default=200, ge=1, le=1000)
    filter: str | None = Field(default=None, max_length=200)


class DeployRequest(BaseModel):
    target_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class WriteRequest(BaseModel):
    content: str = Field(max_length=1024 * 1024)
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    apply: Literal["none", "reload", "restart"] = "reload"


def _token_check(expected: str) -> Callable[..., None]:
    def check(
        creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> None:
        if creds is None or not secrets.compare_digest(
            creds.credentials.encode(), expected.encode()
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid or missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    return check


def create_app(
    sampler: Sampler,
    token: str,
    manage_sampler: bool = True,
    admin_token: str | None = None,
    helper: HelperLike | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if manage_sampler:
            sampler.start()
        yield
        if manage_sampler:
            sampler.stop()

    require_token = _token_check(token)
    control = admin_token is not None and helper is not None

    app = FastAPI(
        title="pimon agent",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/v1/info", dependencies=[Depends(require_token)])
    def info() -> dict[str, Any]:
        return {
            "agent_version": __version__,
            "control_enabled": control,
            **sampler.info,
        }

    @app.get("/api/v1/metrics", dependencies=[Depends(require_token)])
    def metrics() -> dict[str, Any]:
        return sampler.snapshot()

    if not control:
        return app
    assert admin_token is not None and helper is not None
    require_admin = _token_check(admin_token)

    # Sync handlers: helper calls block (validation + restart can take seconds),
    # so FastAPI runs them in its threadpool.
    def call(request: dict[str, Any]) -> Any:
        try:
            return helper.call(request)
        except HelperError as exc:
            raise HTTPException(
                status_code=ERROR_STATUS[exc.code],
                detail={"code": exc.code, "message": exc.message, **exc.detail},
            ) from exc

    admin = [Depends(require_admin)]

    @app.get("/api/v1/services", dependencies=admin)
    def list_services() -> Any:
        return call({"op": "list_services"})

    @app.get("/api/v1/services/{name}", dependencies=admin)
    def describe(name: ServiceName) -> Any:
        return call({"op": "describe", "service": name})

    @app.post("/api/v1/services/{name}/actions/{action}", dependencies=admin)
    def action(
        name: ServiceName, action: Action, body: ActionRequest | None = None
    ) -> Any:
        log.info("service %s: action %s requested", name, action)
        req: dict[str, Any] = {"op": "action", "service": name, "action": action}
        if body and body.zone is not None:
            req["zone"] = body.zone
        return call(req)

    @app.get("/api/v1/services/{name}/files/{file_id}", dependencies=admin)
    def read_file(name: ServiceName, file_id: FileId) -> Any:
        return call({"op": "read_file", "service": name, "file": file_id})

    @app.put("/api/v1/services/{name}/files/{file_id}", dependencies=admin)
    def write_file(name: ServiceName, file_id: FileId, body: WriteRequest) -> Any:
        log.info("service %s: write %s (apply=%s)", name, file_id, body.apply)
        return call(
            {
                "op": "write_file",
                "service": name,
                "file": file_id,
                "content": body.content,
                "expected_sha256": body.expected_sha256,
                "apply": body.apply,
            }
        )

    @app.get("/api/v1/deploy", dependencies=admin)
    def deploy_status() -> Any:
        return call({"op": "deploy_status"})

    @app.post("/api/v1/deploy/check", dependencies=admin)
    def deploy_check() -> Any:
        log.info("deploy: check for updates requested")
        return call({"op": "deploy_check"})

    @app.post("/api/v1/deploy/start", dependencies=admin)
    def deploy_start(body: DeployRequest) -> Any:
        log.info("deploy: start %s requested", body.target_sha[:12])
        return call({"op": "deploy_start", "target": body.target_sha})

    @app.get("/api/v1/stress", dependencies=admin)
    def stress_status() -> Any:
        return call({"op": "stress_status"})

    @app.post("/api/v1/stress/start", dependencies=admin)
    def stress_start(body: StressRequest) -> Any:
        log.info("stress: start %s requested", ",".join(body.areas))
        return call({"op": "stress_start", **body.model_dump(exclude_none=True)})

    @app.post("/api/v1/stress/stop", dependencies=admin)
    def stress_stop() -> Any:
        log.info("stress: stop requested")
        return call({"op": "stress_stop"})

    @app.get("/api/v1/disks", dependencies=admin)
    def image_disks() -> Any:
        return call({"op": "image_disks"})

    @app.get("/api/v1/image", dependencies=admin)
    def image_status() -> Any:
        return call({"op": "image_status"})

    @app.post("/api/v1/image/start", dependencies=admin)
    def image_start(request: Request, body: ImageStartRequest) -> Any:
        # The hub is whoever sent this (with the admin token): fetch from it.
        hub = request.client.host if request.client else "127.0.0.1"
        if ":" in hub:
            hub = f"[{hub}]"
        src = body.source
        log.info("image: write %s to %s requested", body.image_name, body.disk)
        return call(
            {
                "op": "image_start",
                "disk": body.disk,
                "disk_id": body.disk_id,
                "image_name": body.image_name,
                "init_format": body.init_format,
                "customise": body.customise,
                "source": {
                    "url": f"{src.scheme}://{hub}:{src.port}"
                    f"/api/images/blob/{src.image_id}",
                    **src.model_dump(exclude={"scheme", "port", "image_id"}),
                },
            }
        )

    @app.post("/api/v1/image/stop", dependencies=admin)
    def image_stop() -> Any:
        log.info("image: stop requested")
        return call({"op": "image_stop"})

    @app.get("/api/v1/wifi", dependencies=admin)
    def wifi_status() -> Any:
        return call({"op": "wifi_status"})

    @app.post("/api/v1/wifi/radios/{radio}/scan", dependencies=admin)
    def wifi_scan(radio: RadioId) -> Any:
        return call({"op": "wifi_scan", "radio": radio})

    @app.post("/api/v1/wifi/radios/{radio}/survey", dependencies=admin)
    def wifi_survey(radio: RadioId, passes: int = Query(3, ge=1, le=6)) -> Any:
        log.info("wifi: survey on %s (%d passes) requested", radio, passes)
        return call({"op": "wifi_survey", "radio": radio, "passes": passes})

    @app.post("/api/v1/wifi/radios/{radio}/probe", dependencies=admin)
    def wifi_probe(radio: RadioId, body: WifiProbeRequest) -> Any:
        log.info("wifi: active device probe on %s requested", radio)
        return call({"op": "wifi_probe", "radio": radio, "ssid": body.ssid,
                     "bssid": body.bssid, "force": body.force})  # fmt: skip

    @app.put("/api/v1/wifi/radios/{radio}", dependencies=admin)
    def wifi_apply(radio: RadioId, body: WifiApplyRequest) -> Any:
        roles = [r for r, v in body.roles.items() if v is not None]
        log.info("wifi: radio %s roles %s requested", radio, ",".join(roles) or "none")
        return call(
            {
                "op": "wifi_apply",
                "radio": radio,
                "roles": body.roles,
                "force": body.force,
            }
        )

    @app.put("/api/v1/wifi/country", dependencies=admin)
    def wifi_country(body: WifiCountryRequest) -> Any:
        log.info("wifi: country %s requested", body.country)
        return call({"op": "wifi_country", "country": body.country})

    @app.get("/api/v1/kismet", dependencies=admin)
    def kismet_status() -> Any:
        return call({"op": "kismet_status"})

    @app.post("/api/v1/kismet/start", dependencies=admin)
    def kismet_start(body: KismetStartRequest) -> Any:
        log.info("kismet: start on radio %s (%s) requested", body.radio, body.mode)
        return call({"op": "kismet_start", **body.model_dump(exclude_none=True)})

    @app.post("/api/v1/kismet/stop", dependencies=admin)
    def kismet_stop() -> Any:
        log.info("kismet: stop requested")
        return call({"op": "kismet_stop"})

    @app.post("/api/v1/kismet/install", dependencies=admin)
    def kismet_install() -> Any:
        log.info("kismet: install requested")
        return call({"op": "kismet_install"})

    @app.get("/api/v1/kismet/graph", dependencies=admin)
    def kismet_graph() -> Any:
        return call({"op": "kismet_graph"})

    @app.get("/api/v1/catalogue", dependencies=admin)
    def catalogue_status() -> Any:
        return call({"op": "catalogue_status"})

    @app.post("/api/v1/catalogue/{item}/{action}", dependencies=admin)
    def catalogue_start(
        item: ItemId, action: Literal["install", "remove"], body: CatalogueRequest
    ) -> Any:
        log.info("catalogue: %s %s requested", action, item)
        return call({"op": f"catalogue_{action}", "item": item, **body.model_dump()})

    @app.get("/api/v1/kiwix", dependencies=admin)
    def kiwix_status() -> Any:
        return call({"op": "kiwix_status"})

    @app.post("/api/v1/kiwix/download", dependencies=admin)
    def kiwix_download(body: KiwixDownloadRequest) -> Any:
        log.info("kiwix: download %s requested", ", ".join(body.paths))
        return call({"op": "kiwix_download", "paths": body.paths})

    @app.post("/api/v1/kiwix/cancel", dependencies=admin)
    def kiwix_cancel() -> Any:
        log.info("kiwix: download stop requested")
        return call({"op": "kiwix_cancel"})

    @app.post("/api/v1/kiwix/delete", dependencies=admin)
    def kiwix_delete(body: KiwixDeleteRequest) -> Any:
        log.info("kiwix: delete %s requested", body.file)
        return call({"op": "kiwix_delete", **body.model_dump()})

    @app.get("/api/v1/wtools", dependencies=admin)
    def wtools_status() -> Any:
        return call({"op": "wtools_status"})

    @app.post("/api/v1/wtools/install", dependencies=admin)
    def wtools_install(body: WToolsRequest) -> Any:
        log.info("wtools: install %s requested", ",".join(body.tools))
        return call({"op": "wtools_install", "tools": body.tools})

    @app.post("/api/v1/wtools/remove", dependencies=admin)
    def wtools_remove(body: WToolsRequest) -> Any:
        log.info("wtools: remove %s requested", ",".join(body.tools))
        return call({"op": "wtools_remove", "tools": body.tools})

    @app.get("/api/v1/capture", dependencies=admin)
    def capture_status() -> Any:
        return call({"op": "capture_status"})

    @app.post("/api/v1/capture/start", dependencies=admin)
    def capture_start(body: CaptureStartRequest) -> Any:
        log.info("capture: %s on %s %s", body.tool, body.radio,
                 f"hop {body.band}" if body.hop else f"ch {body.channel}")  # fmt: skip
        return call({"op": "capture_start", **body.model_dump()})

    @app.post("/api/v1/capture/stop", dependencies=admin)
    def capture_stop() -> Any:
        log.info("capture: stop requested")
        return call({"op": "capture_stop"})

    @app.post("/api/v1/capture/delete", dependencies=admin)
    def capture_delete(body: CaptureDeleteRequest) -> Any:
        return call({"op": "capture_delete", "name": body.name})

    @app.post("/api/v1/capture/analyze", dependencies=admin)
    def capture_analyze(body: CaptureAnalyzeRequest) -> Any:
        log.info("capture: analyze %s", body.name)
        return call({"op": "capture_analyze", "name": body.name})

    @app.post("/api/v1/capture/graph", dependencies=admin)
    def capture_graph(body: CaptureAnalyzeRequest) -> Any:
        return call({"op": "capture_graph", "name": body.name})

    @app.post("/api/v1/capture/devices", dependencies=admin)
    def capture_devices(body: CaptureAnalyzeRequest) -> Any:
        return call({"op": "capture_devices", "name": body.name})

    @app.post("/api/v1/capture/auth", dependencies=admin)
    def capture_auth(body: CaptureAnalyzeRequest) -> Any:
        return call({"op": "capture_auth", "name": body.name})

    @app.get("/api/v1/capture/owned", dependencies=admin)
    def capture_owned() -> Any:
        return call({"op": "capture_owned_list"})

    @app.post("/api/v1/capture/owned", dependencies=admin)
    def capture_owned_add(body: CaptureOwnedAddRequest) -> Any:
        return call({"op": "capture_owned_add", "kind": body.kind,
                     "value": body.value, "label": body.label})  # fmt: skip

    @app.post("/api/v1/capture/owned/remove", dependencies=admin)
    def capture_owned_remove(body: CaptureOwnedRemoveRequest) -> Any:
        return call({"op": "capture_owned_remove", "kind": body.kind,
                     "value": body.value})  # fmt: skip

    # ---------------------------------------------------------------- router
    @app.get("/api/v1/router", dependencies=admin)
    def router_status() -> Any:
        return call({"op": "router_status"})

    @app.get("/api/v1/router/config", dependencies=admin)
    def router_config() -> Any:
        return call({"op": "router_config_get"})

    @app.post("/api/v1/router/config", dependencies=admin)
    def router_config_set(body: RouterConfigRequest) -> Any:
        # The admin password is deliberately not logged.
        return call({"op": "router_config_set", "config": body.model_dump()})

    @app.post("/api/v1/router/config/clear", dependencies=admin)
    def router_config_clear() -> Any:
        return call({"op": "router_config_clear"})

    @app.get("/api/v1/router/clients", dependencies=admin)
    def router_clients() -> Any:
        return call({"op": "router_clients"})

    @app.get("/api/v1/router/wifi", dependencies=admin)
    def router_wifi() -> Any:
        return call({"op": "router_wifi"})

    @app.get("/api/v1/router/portmappings", dependencies=admin)
    def router_portmappings() -> Any:
        return call({"op": "router_portmappings"})

    @app.post("/api/v1/router/reboot", dependencies=admin)
    def router_reboot() -> Any:
        return call({"op": "router_reboot"})

    @app.post("/api/v1/router/ssid", dependencies=admin)
    def router_ssid(body: RouterIndexEnabledRequest) -> Any:
        return call({"op": "router_ssid_enabled", "index": body.index,
                     "enabled": body.enabled})  # fmt: skip

    @app.post("/api/v1/router/radio", dependencies=admin)
    def router_radio(body: RouterIndexEnabledRequest) -> Any:
        return call({"op": "router_radio_enabled", "index": body.index,
                     "enabled": body.enabled})  # fmt: skip

    @app.post("/api/v1/router/ssid-name", dependencies=admin)
    def router_ssid_name(body: RouterSsidNameRequest) -> Any:
        return call({"op": "router_ssid_name", "index": body.index,
                     "name": body.name})  # fmt: skip

    @app.post("/api/v1/router/passphrase", dependencies=admin)
    def router_passphrase(body: RouterPassphraseRequest) -> Any:
        # The passphrase is deliberately not logged.
        return call({"op": "router_passphrase", "index": body.index,
                     "passphrase": body.passphrase})  # fmt: skip

    @app.post("/api/v1/router/portmapping", dependencies=admin)
    def router_pf_add(body: RouterPortForwardRequest) -> Any:
        return call({"op": "router_pf_add", **body.model_dump()})

    @app.post("/api/v1/router/portmapping/delete", dependencies=admin)
    def router_pf_delete(body: RouterIndexRequest) -> Any:
        return call({"op": "router_pf_delete", "index": body.index})

    @app.get("/api/v1/router/firewall", dependencies=admin)
    def router_firewall() -> Any:
        return call({"op": "router_firewall"})

    @app.post("/api/v1/router/firewall/security", dependencies=admin)
    def router_fw_security(body: RouterFirewallSecurityRequest) -> Any:
        return call({"op": "router_fw_security", **body.model_dump()})

    @app.post("/api/v1/router/firewall/rule", dependencies=admin)
    def router_fw_rule_add(body: RouterFirewallRuleAddRequest) -> Any:
        return call(
            {"op": "router_fw_rule_add", "chain": body.chain, "params": body.params}
        )

    @app.post("/api/v1/router/firewall/rule/set", dependencies=admin)
    def router_fw_rule_set(body: RouterFirewallRuleSetRequest) -> Any:
        return call(
            {
                "op": "router_fw_rule_set",
                "chain": body.chain,
                "index": body.index,
                "params": body.params,
            }
        )

    @app.post("/api/v1/router/firewall/rule/delete", dependencies=admin)
    def router_fw_rule_delete(body: RouterFirewallRuleDeleteRequest) -> Any:
        return call(
            {"op": "router_fw_rule_delete", "chain": body.chain, "index": body.index}
        )

    @app.get("/api/v1/router/backups", dependencies=admin)
    def router_backups() -> Any:
        return call({"op": "router_backup_list"})

    @app.post("/api/v1/router/backups", dependencies=admin)
    def router_backup_create() -> Any:
        return call({"op": "router_backup_create"})

    @app.post("/api/v1/router/backups/restore-firewall", dependencies=admin)
    def router_backup_restore_fw(body: RouterBackupRestoreRequest) -> Any:
        return call(
            {"op": "router_backup_restore_fw", "file": body.file, "apply": body.apply}
        )

    @app.get("/api/v1/router/blocks", dependencies=admin)
    def router_blocks() -> Any:
        return call({"op": "router_blocks"})

    @app.post("/api/v1/router/block", dependencies=admin)
    def router_block(body: RouterMacRequest) -> Any:
        return call({"op": "router_block", "mac": body.mac})

    @app.post("/api/v1/router/unblock", dependencies=admin)
    def router_unblock(body: RouterMacRequest) -> Any:
        return call({"op": "router_unblock", "mac": body.mac})

    @app.post("/api/v1/router/reconcile", dependencies=admin)
    def router_reconcile() -> Any:
        return call({"op": "router_reconcile"})

    @app.post("/api/v1/router/pause", dependencies=admin)
    def router_pause(body: RouterPauseRequest) -> Any:
        return call({"op": "router_pause", "mac": body.mac, "minutes": body.minutes})

    @app.post("/api/v1/router/schedule", dependencies=admin)
    def router_schedule_add(body: RouterScheduleAddRequest) -> Any:
        return call(
            {
                "op": "router_schedule_add",
                "mac": body.mac,
                "days": body.days,
                "start": body.start,
                "end": body.end,
                "label": body.label,
            }
        )

    @app.post("/api/v1/router/schedule/delete", dependencies=admin)
    def router_schedule_delete(body: RouterScheduleIdRequest) -> Any:
        return call({"op": "router_schedule_delete", "id": body.id})

    @app.post("/api/v1/router/schedule/enable", dependencies=admin)
    def router_schedule_enable(body: RouterScheduleEnableRequest) -> Any:
        return call(
            {"op": "router_schedule_enable", "id": body.id, "enabled": body.enabled}
        )

    @app.post("/api/v1/router/speedtest", dependencies=admin)
    async def router_speedtest(body: RouterSpeedtestRequest) -> Any:
        # Runs on the agent itself (not via the helper): outbound HTTP to
        # Cloudflare, so the blocking work goes to a thread.
        return await run_in_threadpool(
            speedtest.run_speedtest, body.down_bytes, body.up_bytes
        )

    @app.get("/api/v1/capture/keys", dependencies=admin)
    def capture_keys() -> Any:
        return call({"op": "capture_keys_list"})

    @app.post("/api/v1/capture/keys", dependencies=admin)
    def capture_keys_add(body: CaptureKeyAddRequest) -> Any:
        # The passphrase is deliberately not logged.
        log.info("capture: adding a WPA decryption key")
        return call({"op": "capture_keys_add", "ssid": body.ssid,
                     "passphrase": body.passphrase})  # fmt: skip

    @app.post("/api/v1/capture/keys/remove", dependencies=admin)
    def capture_keys_remove(body: CaptureKeyRemoveRequest) -> Any:
        return call({"op": "capture_keys_remove", "ssid": body.ssid})

    @app.post("/api/v1/capture/inspect", dependencies=admin)
    def capture_inspect(body: CaptureInspectRequest) -> Any:
        return call(
            {
                "op": "capture_inspect",
                "name": body.name,
                "packet": body.packet,
                "offset": body.offset,
                "limit": body.limit,
                "filter": body.filter,
            }
        )

    @app.get("/api/v1/capture/files/{name}", dependencies=admin)
    def capture_file(name: Annotated[str, Path(pattern=_PCAP_PATTERN)]) -> Any:
        # The helper owns the directory; it validates the name and hands back a
        # path the agent (same node) streams. 0755 dir / 0644 file let it read.
        info = call({"op": "capture_status"})
        out_dir = pathlib.Path(info["out_dir"])
        path = out_dir / name
        if not path.is_file():
            raise HTTPException(status_code=404, detail="no such capture file")
        return FileResponse(
            path, media_type="application/vnd.tcpdump.pcap", filename=name
        )

    @app.get("/api/v1/units/{unit}", dependencies=admin)
    def unit_inspect(unit: UnitName) -> Any:
        return call({"op": "unit_inspect", "unit": unit})

    @app.post("/api/v1/units/{unit}/{action}", dependencies=admin)
    def unit_action(unit: UnitName, action: UnitAction) -> Any:
        log.info("unit %s: %s requested", unit, action)
        try:
            return call({"op": f"unit_{action}", "unit": unit})
        finally:
            # The failed list is otherwise up to a minute old: refresh it now
            # so the dashboard's next poll shows the outcome, good or bad.
            try:
                sampler.slow_once()
            except Exception:  # noqa: BLE001 - the action's answer matters more
                log.exception("refreshing failed units after %s failed", action)

    @app.get("/api/v1/os", dependencies=admin)
    def os_status() -> Any:
        return call({"op": "os_status"})

    @app.post("/api/v1/os/actions/{action}", dependencies=admin)
    def os_action(action: OsAction, body: OsActionRequest | None = None) -> Any:
        log.info("os: %s requested", action)
        if action == "reboot":
            return call({"op": "os_reboot"})
        request: dict[str, Any] = {"op": "os_start", "action": action}
        if action == "restart":
            request["units"] = body.units if body else None
        return call(request)

    return app
