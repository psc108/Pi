"""Wire format shared by the helper and the agent's helper client.

One JSON object per connection in each direction, newline-terminated:

    request:  {"op": "...", "service": "...", ...}
    response: {"ok": true, "result": ...}
           |  {"ok": false, "code": "...", "message": "...", "detail": {...}}
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

MAX_MESSAGE_BYTES = 2 * 1024 * 1024
DEFAULT_SOCKET_PATH = Path("/run/pimon/helper.sock")

# Error codes, and the HTTP status the agent maps each one to.
ERROR_STATUS = {
    "invalid": 422,  # malformed request or value
    "not_found": 404,  # unknown service or config file
    "conflict": 409,  # file changed since the caller read it, or a job is running
    "forbidden": 403,  # disabled in helper.yaml
    "rejected": 422,  # new config failed validation; nothing was changed
    "failed": 502,  # command failed; any config change was rolled back
    "unavailable": 503,  # helper socket missing or refusing connections
    "timeout": 504,
    "internal": 500,
}


class HelperError(Exception):
    def __init__(
        self, code: str, message: str, detail: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code if code in ERROR_STATUS else "internal"
        self.message = message
        self.detail = detail or {}

    def to_response(self) -> dict[str, Any]:
        return {
            "ok": False,
            "code": self.code,
            "message": self.message,
            "detail": self.detail,
        }


class HelperClient:
    """Blocking client used by the agent (from FastAPI's threadpool)."""

    def __init__(self, socket_path: Path, timeout: float = 150.0) -> None:
        self.socket_path = socket_path
        self.timeout = timeout

    def call(self, request: dict[str, Any]) -> Any:
        payload = json.dumps(request).encode() + b"\n"
        chunks: list[bytes] = []
        total = 0
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout)
                sock.connect(str(self.socket_path))
                sock.sendall(payload)
                sock.shutdown(socket.SHUT_WR)
                while chunk := sock.recv(65536):
                    total += len(chunk)
                    if total > MAX_MESSAGE_BYTES:
                        raise HelperError("internal", "helper response too large")
                    chunks.append(chunk)
        except TimeoutError as exc:
            raise HelperError(
                "timeout", f"helper did not answer within {self.timeout:.0f}s"
            ) from exc
        except (FileNotFoundError, ConnectionRefusedError, PermissionError) as exc:
            raise HelperError(
                "unavailable",
                f"privileged helper not reachable at {self.socket_path} ({exc}); "
                "install it with: deploy/install.sh --role agent --enable-control",
            ) from exc
        except OSError as exc:
            raise HelperError(
                "unavailable", f"helper connection failed: {exc}"
            ) from exc

        try:
            resp = json.loads(b"".join(chunks))
        except ValueError as exc:
            raise HelperError("internal", "helper sent an invalid response") from exc
        if not isinstance(resp, dict):
            raise HelperError("internal", "helper sent an invalid response")
        if resp.get("ok") is True:
            return resp.get("result")
        raise HelperError(
            str(resp.get("code", "internal")),
            str(resp.get("message", "helper error")),
            resp.get("detail") if isinstance(resp.get("detail"), dict) else None,
        )
