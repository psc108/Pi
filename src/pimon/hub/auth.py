"""Optional HTTP Basic auth for the dashboard, with scrypt password hashes."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

_N, _R, _P = 2**14, 8, 1
# /api/join: a new Pi has no login, only a join code (checked there).
_OPEN_PATHS = {"/healthz", "/api/join"}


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


class BasicAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: object, username: str, password_hash: str) -> None:
        super().__init__(app)
        self.username = username
        self.password_hash = password_hash
        # scrypt is deliberately slow (~50 ms); cache the last good header so the
        # dashboard's 5 s polling doesn't pay it on every request.
        self._verified: str | None = None

    async def dispatch(self, request: Request, call_next: object) -> Response:
        if request.url.path in _OPEN_PATHS:
            return await call_next(request)  # type: ignore[operator]
        if self._authorised(request):
            # Shared scope, so endpoints can attribute actions (audit log).
            request.scope["pimon.user"] = self.username
            return await call_next(request)  # type: ignore[operator]
        return PlainTextResponse(
            "authentication required",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="pimon"'},
        )

    def _authorised(self, request: Request) -> bool:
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
            user.encode(), self.username.encode()
        ) and verify_password(password, self.password_hash)
        if ok:
            self._verified = header
        return ok
