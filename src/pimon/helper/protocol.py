"""Wire format shared by the helper and the agent's helper client.

One JSON object per connection in each direction, newline-terminated:

    request:  {"op": "...", "service": "...", ...}
    response: {"ok": true, "result": ...}
           |  {"ok": false, "code": "...", "message": "...", "detail": {...}}
"""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import Any

MAX_MESSAGE_BYTES = 2 * 1024 * 1024
DEFAULT_SOCKET_PATH = Path("/run/pimon/helper.sock")

# Requests that change nothing: not logged by the helper, and safe to send
# again when the helper closed the connection without answering.
READ_ONLY_OPS = frozenset(
    {
        "list_services",
        "describe",
        "read_file",
        "deploy_status",
        "os_status",
        # systemctl status + journal for one unit.
        "unit_inspect",
        "stress_status",
        "image_status",
        "image_disks",
        "wifi_status",
        # Scanning tunes the radio briefly but changes no settings.
        "wifi_scan",
        "wifi_survey",
        "kismet_status",
        "kismet_graph",
        "wtools_status",
        "catalogue_status",
        "capture_status",
        # Reading a saved capture with tshark changes nothing; safe to retry.
        "capture_inspect",
        "capture_graph",
        "capture_devices",
        "capture_auth",
        "capture_owned_list",
        "router_config_get",
        "router_status",
        "router_clients",
        "router_wifi",
        "router_portmappings",
        "router_firewall",
        "router_backup_list",
        "router_blocks",
        "capture_keys_list",
    }
)
# systemd closes connections past the socket's MaxConnections at once; a page
# that asks for several statuses together can hit that. Back off and retry.
RETRY_DELAYS = (0.2, 0.5, 1.0, 2.0, 3.0)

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
        # True when the helper never saw the request (connection refused or
        # dropped unanswered): safe to retry a read-only request.
        self.busy = False

    def to_response(self) -> dict[str, Any]:
        return {
            "ok": False,
            "code": self.code,
            "message": self.message,
            "detail": self.detail,
        }


def _busy(message: str) -> HelperError:
    exc = HelperError("unavailable", f"{message} (too many requests at once?)")
    exc.busy = True
    return exc


class HelperClient:
    """Blocking client used by the agent (from FastAPI's threadpool)."""

    def __init__(self, socket_path: Path, timeout: float = 150.0) -> None:
        self.socket_path = socket_path
        self.timeout = timeout

    def call(self, request: dict[str, Any]) -> Any:
        payload = json.dumps(request).encode() + b"\n"
        retry = request.get("op") in READ_ONLY_OPS
        for delay in RETRY_DELAYS if retry else ():
            try:
                return self._call_once(payload)
            except HelperError as exc:
                if not exc.busy:
                    raise
            time.sleep(delay)
        return self._call_once(payload)

    def _call_once(self, payload: bytes) -> Any:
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
        except (ConnectionResetError, BrokenPipeError) as exc:
            raise _busy(f"helper connection failed: {exc}") from exc
        except OSError as exc:
            raise HelperError(
                "unavailable", f"helper connection failed: {exc}"
            ) from exc

        if not chunks:
            raise _busy("the helper closed the connection without answering")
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
