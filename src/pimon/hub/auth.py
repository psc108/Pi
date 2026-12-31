"""Optional HTTP Basic auth for the dashboard, with scrypt password hashes."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import re
import secrets

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from pimon.common import read_secret
from pimon.hub.config import ROLES, HubConfig

_N, _R, _P = 2**14, 8, 1
# /api/join: a new Pi has no login, only a join code (checked there).
_OPEN_PATHS = {"/healthz", "/api/join"}
_BLOB_PREFIX = "/api/images/blob/"
_MAP_BLOB_PREFIX = "/api/maps/handover/blob/"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P)
    return "$".join(
        [
            "scrypt",
            str(_N),
            str(_R),
            str(_P),
            base64.b64encode(salt).decode(),
            base64.b64encode(digest).decode(),
        ]
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = encoded.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        digest = hashlib.scrypt(
            password.encode(), salt=salt, n=int(n), r=int(r), p=int(p)
        )
    except (ValueError, binascii.Error):
        return False
    return hmac.compare_digest(digest, expected)


# Least role each request needs. Reads are for everyone signed in; service
# actions (start/stop/reload, config files, unbound records) and map markers
# for operators; every other change (deploys, OS upgrades, reboots, stress tests, the
# cluster page) for admins. Unknown changes default to admin.
_OPERATOR_PATHS = re.compile(r"^/api/nodes/[^/]+/services/|^/api/maps/markers(/|$)")
# Reads that are not for everyone: a captured pcap holds real traffic, so
# downloading one needs admin even though it is a GET; so does the live Kismet
# map, which lists device addresses (and locations when GPS is present), and
# the catalogue status, which has install logs and settings; so does a unit's
# journal, which can carry anything a service logs.
_ADMIN_GET_PATHS = re.compile(
    r"^/api/nodes/[^/]+/(capture/files/|capture/keys$|capture/owned$"
    r"|catalogue$|units/[^/]+$"
    r"|router(/config|/clients|/wifi|/portmappings|/firewall|/backups"
    r"|/blocks|/usage(/[^/]+)?|/activity|/speedtests)?$|kismet/graph$)"
)
_RANK = {role: i for i, role in enumerate(ROLES)}
PROXY_SECRET_HEADER = "x-pimon-proxy-secret"


def required_role(method: str, path: str) -> str:
    if method in ("GET", "HEAD", "OPTIONS"):
        return "admin" if _ADMIN_GET_PATHS.match(path) else "viewer"
    if _OPERATOR_PATHS.match(path):
        return "operator"
    return "admin"


def role_from_groups(groups: list[str], mapping: dict[str, str]) -> str:
    roles = {mapping.get(g.strip().lower()) for g in groups}
    for role in reversed(ROLES):  # the highest any of the groups grants
        if role in roles:
            return role
    return "viewer"


def _in(addr: str, networks: list[str]) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in ipaddress.ip_network(n, strict=False) for n in networks)


def _loopback(addr: str) -> bool:
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


class AuthMiddleware(BaseHTTPMiddleware):
    """Who is asking, and may they?

    - Through the front door: a trusted proxy address *and* the shared secret,
      then the user and role come from Authelia's headers.
    - Password (Basic) login: from anywhere if there is no front door,
      otherwise only from the hub host itself (the way in when it is down).
    - No login configured at all: reads are open and every control endpoint
      refuses by itself (see HubConfig.control_enabled).

    Sets scope["pimon.user"], ["pimon.role"], ["pimon.via"] and
    ["pimon.client"] (the real client address, behind the proxy too).
    """

    def __init__(self, app: object, cfg: HubConfig) -> None:
        super().__init__(app)
        self.cfg = cfg
        self.proxy = cfg.proxy_auth
        self.secret = read_secret(self.proxy.secret_file) if self.proxy else None
        # scrypt is deliberately slow (~50 ms); cache the last good header so the
        # dashboard's 5 s polling doesn't pay it on every request.
        self._verified: str | None = None

    async def dispatch(self, request: Request, call_next: object) -> Response:
        peer = request.client.host if request.client else ""
        scope = request.scope
        proxied = self._from_front_door(request, peer)
        scope["pimon.client"] = self._real_client(request) if proxied else peer
        # Image downloads, and a map move's files, fetched by a node's helper
        # carry a one-time ticket instead, checked by the endpoint itself.
        path = request.url.path
        if path in _OPEN_PATHS or (
            path.startswith((_BLOB_PREFIX, _MAP_BLOB_PREFIX))
            and request.method in ("GET", "HEAD")
        ):
            return await call_next(request)  # type: ignore[operator]

        if proxied:
            assert self.proxy is not None
            user = request.headers.get(self.proxy.user_header, "").strip()
            if not user:
                return _deny(403, "the front door sent no signed-in user")
            groups = request.headers.get(self.proxy.groups_header, "").split(",")
            role = role_from_groups(groups, self.proxy.group_roles)
            scope.update({"pimon.user": user, "pimon.role": role, "pimon.via": "proxy"})
        elif self.cfg.auth and (self.proxy is None or _loopback(peer)):
            if not self._basic_ok(request):
                return PlainTextResponse(
                    "authentication required",
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="pimon"'},
                )
            via = "local" if self.proxy else "password"
            scope.update(
                {"pimon.user": self.cfg.auth.username, "pimon.role": "admin",
                 "pimon.via": via}
            )  # fmt: skip
        elif self.proxy is not None:
            return _deny(403, "sign in through the front door")
        else:
            scope.update({"pimon.user": None, "pimon.role": None, "pimon.via": None})
            return await call_next(request)  # type: ignore[operator]

        need = required_role(request.method, request.url.path)
        if _RANK[scope["pimon.role"]] < _RANK[need]:
            return _deny(
                403, f"this needs the {need} role; you are signed in as a "
                f"{scope['pimon.role']}"
            )  # fmt: skip
        return await call_next(request)  # type: ignore[operator]

    def _from_front_door(self, request: Request, peer: str) -> bool:
        if self.proxy is None or not self.secret:
            return False
        if not _in(peer, self.proxy.trusted_proxies):
            return False
        sent = request.headers.get(PROXY_SECRET_HEADER, "")
        return hmac.compare_digest(sent.encode(), self.secret.encode())

    @staticmethod
    def _real_client(request: Request) -> str:
        real = request.headers.get("x-real-ip", "").strip()
        if real:
            return real
        fwd = request.headers.get("x-forwarded-for", "")
        return fwd.split(",")[-1].strip() if fwd else ""

    def _basic_ok(self, request: Request) -> bool:
        assert self.cfg.auth is not None
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("basic "):
            return False
        if self._verified is not None and hmac.compare_digest(header, self._verified):
            return True
        try:
            user, _, password = base64.b64decode(header[6:]).decode().partition(":")
        except (binascii.Error, UnicodeDecodeError):
            return False
        ok = hmac.compare_digest(
            user.encode(), self.cfg.auth.username.encode()
        ) and verify_password(password, self.cfg.auth.password_hash)
        if ok:
            self._verified = header
        return ok


def _deny(status: int, message: str) -> Response:
    return JSONResponse({"detail": message}, status_code=status)
