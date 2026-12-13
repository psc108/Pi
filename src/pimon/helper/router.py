"""BT/EE Smart Hub administration over USP (TR-369).

Folded in from the retired HouseSentinel project. The root helper owns the
router's admin credentials (stored 0600, password never returned) and runs the
USP client, so the admin password never leaves root-land — the same containment
as the WPA decryption keys. A short-lived USP session is opened per operation
(as HouseSentinel did for its admin actions); Phase 1 has no long-lived poller.

Transport and protobuf (paho-mqtt, protobuf) are imported lazily, so a node
without the ``router`` extra installed still loads the helper — it just reports
that router support is not installed when asked to talk to a hub.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pimon.helper.config import RouterConfig
from pimon.helper.protocol import HelperError

# --- TR-181 object paths ---------------------------------------------------
DEVICE_INFO = "Device.DeviceInfo."
HOSTS = "Device.Hosts.Host."
WIFI_RADIO = "Device.WiFi.Radio."
WIFI_SSID = "Device.WiFi.SSID."
NAT_PORT_MAPPING = "Device.NAT.PortMapping."
CMD_REBOOT = "Device.Reboot()"

_SCOPES = ("admin", "open")
_PROTOCOLS = ("TCP", "UDP")
# BT/EE hubs render the serial with '+' separators (e.g. +119746+2632003198);
# other firmwares show ':' — both are accepted and stored (and used in the USP
# topics) verbatim.
_SERIAL_RE = re.compile(r"^[A-Za-z0-9:+._-]{1,64}$")
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9:+._-]{1,128}$")


# --- flat-Get parsing helpers (from HouseSentinel datamodel) ---------------
def _group_by_instance(flat: dict[str, str], base: str) -> dict[int, dict[str, str]]:
    """Group a flat Get result under ``base`` into {index: {leaf: value}}."""
    out: dict[int, dict[str, str]] = defaultdict(dict)
    if not base.endswith("."):
        base += "."
    for path, value in flat.items():
        if not path.startswith(base):
            continue
        m = re.match(r"(\d+)\.(.+)", path[len(base) :])
        if m:
            out[int(m.group(1))][m.group(2)] = value
    return dict(sorted(out.items()))


def _first(d: dict[str, str], *keys: str, default: str = "") -> str:
    for k in keys:
        if d.get(k, "") != "":
            return d[k]
    return default


def _as_bool(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "up", "enabled")


def _as_int(v: str) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _deviceinfo_view(flat: dict[str, str]) -> dict[str, Any]:
    g = {k[len(DEVICE_INFO) :]: v for k, v in flat.items() if k.startswith(DEVICE_INFO)}
    return {
        "model": _first(g, "ModelName", "ProductClass"),
        "manufacturer": _first(g, "Manufacturer"),
        "software_version": _first(g, "SoftwareVersion"),
        "hardware_version": _first(g, "HardwareVersion"),
        "serial": _first(g, "SerialNumber"),
        "uptime_s": _as_int(_first(g, "UpTime", default="0")),
    }


def _host_view(idx: int, d: dict[str, str]) -> dict[str, Any]:
    return {
        "index": idx,
        "hostname": _first(
            d,
            "HostName",
            "X_BT-COM_HostName",
            "X_BT-COM_UserHostName",
            default="(unknown)",
        ),
        "mac": _first(d, "PhysAddress", "MACAddress").upper(),
        "ip": _first(d, "IPAddress", "IPv4Address.1.IPAddress"),
        "active": _as_bool(_first(d, "Active", default="0")),
        "interface": _first(d, "Layer1Interface", "InterfaceType"),
        "wan_bytes_recv": _as_int(
            _first(d, "WANStats.BytesReceived", "Stats.BytesReceived")
        ),
        "wan_bytes_sent": _as_int(_first(d, "WANStats.BytesSent", "Stats.BytesSent")),
    }


def _radio_view(idx: int, d: dict[str, str]) -> dict[str, Any]:
    return {
        "index": idx,
        "name": _first(d, "Name", "Alias", default=f"Radio.{idx}"),
        "enabled": _as_bool(_first(d, "Enable", default="0")),
        "band": _first(d, "OperatingFrequencyBand", "SupportedFrequencyBands"),
        "channel": _first(d, "Channel"),
        "status": _first(d, "Status"),
    }


def _ssid_view(idx: int, d: dict[str, str]) -> dict[str, Any]:
    return {
        "index": idx,
        "ssid": _first(d, "SSID"),
        "enabled": _as_bool(_first(d, "Enable", default="0")),
        "status": _first(d, "Status"),
        "bssid": _first(d, "BSSID", "MACAddress"),
        # Reference to the Radio this SSID runs on, e.g. "Device.WiFi.Radio.2";
        # used to label the band (a multi-band hub repeats each SSID per band).
        "radio_ref": _first(d, "LowerLayers"),
        "band": "",
    }


def _portmapping_view(idx: int, d: dict[str, str]) -> dict[str, Any]:
    return {
        "index": idx,
        "external_port": _first(d, "ExternalPort"),
        "internal_port": _first(d, "InternalPort"),
        "internal_client": _first(d, "InternalClient"),
        "protocol": _first(d, "Protocol"),
        "description": _first(d, "Description"),
        "enabled": _as_bool(_first(d, "Enable", default="0")),
    }


@dataclass
class RouterTransport:
    """Connection parameters for the USP client (see usp.client.Transport)."""

    hub_host: str
    hub_port: int
    hub_ws_path: str
    hub_user: str
    hub_password: str
    hub_serial: str
    hub_agent_id: str
    usp_scope: str
    usp_timeout_s: float

    @property
    def controller_id(self) -> str:
        return "usp-gui-admin" if self.usp_scope == "admin" else "usp-gui-open"

    @property
    def request_topic(self) -> str:
        return f"/{self.hub_serial}/usp/{self.usp_scope}/request"

    @property
    def response_topic(self) -> str:
        return f"/{self.hub_serial}/usp/{self.usp_scope}/response"

    def reply_to_topic(self, device_id: str) -> str:
        return f"/{self.hub_serial}/usp/{self.usp_scope}/reply-to/{device_id}"


# Non-secret config keys, with their defaults for a BT/EE Smart Hub.
_DEFAULTS: dict[str, Any] = {
    "host": "192.168.1.254",
    "port": 443,
    "ws_path": "/ws",
    "user": "admin",
    "serial": "",
    "agent_id": "",
    "scope": "admin",
}


class RouterController:
    """Credential store plus USP read/control operations for one hub."""

    def __init__(self, cfg: RouterConfig):
        self.cfg = cfg

    # ------------------------------------------------------------ config
    @property
    def _config_path(self) -> Path:
        return self.cfg.state_dir / "router.json"

    def _read_config(self) -> dict[str, Any]:
        try:
            data = json.loads(self._config_path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_config(self, data: dict[str, Any]) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.chmod(0o600)
        tmp.replace(self._config_path)

    def config_get(self) -> dict[str, Any]:
        """The stored connection settings, WITHOUT the password. ``configured``
        is true when enough is present to attempt a connection."""
        stored = self._read_config()
        view = {k: stored.get(k, _DEFAULTS[k]) for k in _DEFAULTS}
        has_pw = bool(stored.get("password"))
        return {
            **view,
            "has_password": has_pw,
            "configured": bool(view["serial"] and has_pw),
        }

    def config_set(self, fields: dict[str, Any]) -> dict[str, Any]:
        """Store connection settings. ``password`` is optional: when omitted or
        empty, any existing password is kept. Everything else is replaced."""
        stored = self._read_config()
        host = str(fields.get("host") or _DEFAULTS["host"]).strip()
        if not host:
            raise HelperError("invalid", "a router host/IP is required")
        port = fields.get("port", _DEFAULTS["port"])
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise HelperError("invalid", "port must be 1–65535")
        ws_path = str(fields.get("ws_path") or _DEFAULTS["ws_path"]).strip()
        if not ws_path.startswith("/"):
            raise HelperError("invalid", "ws_path must start with '/'")
        user = str(fields.get("user") or _DEFAULTS["user"]).strip()
        if not user:
            raise HelperError("invalid", "a username is required")
        scope = str(fields.get("scope") or _DEFAULTS["scope"]).strip()
        if scope not in _SCOPES:
            raise HelperError("invalid", "scope must be 'admin' or 'open'")
        serial = str(fields.get("serial") or "").strip()
        if not serial or not _SERIAL_RE.match(serial):
            raise HelperError("invalid", "a valid hub serial is required")
        agent_id = str(fields.get("agent_id") or "").strip()
        if not agent_id:
            # GUI template; 012345 is a placeholder OUI — pin the real value
            # captured from a live session when known.
            agent_id = f"os::012345-{serial}"
        if not _AGENT_ID_RE.match(agent_id):
            raise HelperError("invalid", "agent_id has invalid characters")

        new = {
            "host": host,
            "port": port,
            "ws_path": ws_path,
            "user": user,
            "scope": scope,
            "serial": serial,
            "agent_id": agent_id,
        }
        pw = fields.get("password")
        if isinstance(pw, str) and pw:
            new["password"] = pw
        elif stored.get("password"):
            new["password"] = stored["password"]
        self._write_config(new)
        return self.config_get()

    def config_clear(self) -> dict[str, Any]:
        """Forget the router entirely (credentials included)."""
        self._config_path.unlink(missing_ok=True)
        return self.config_get()

    # ------------------------------------------------------------ transport
    def _transport(self) -> RouterTransport:
        c = self._read_config()
        if not c.get("serial") or not c.get("password") or not c.get("agent_id"):
            raise HelperError(
                "invalid",
                "the router is not configured yet — add its serial, endpoint id "
                "and admin password first",
            )
        return RouterTransport(
            hub_host=c.get("host", _DEFAULTS["host"]),
            hub_port=int(c.get("port", _DEFAULTS["port"])),
            hub_ws_path=c.get("ws_path", _DEFAULTS["ws_path"]),
            hub_user=c.get("user", _DEFAULTS["user"]),
            hub_password=c["password"],
            hub_serial=c["serial"],
            hub_agent_id=c["agent_id"],
            usp_scope=c.get("scope", _DEFAULTS["scope"]),
            usp_timeout_s=self.cfg.usp_timeout_s,
        )

    @staticmethod
    def _usp():
        """Import the vendored USP client, turning a missing optional dependency
        (paho-mqtt / protobuf) into a clean HelperError rather than a 500."""
        try:
            from pimon.helper.usp import client as mod
        except Exception as exc:  # noqa: BLE001 - optional dependency
            raise HelperError(
                "failed",
                "router support is not installed on this node "
                "(run install.sh --with-router, or pip install 'pimon[router]')",
            ) from exc
        return mod

    def _client(self):
        """Open a USP session to the configured hub, mapping transport and
        import failures to HelperError. Caller must close it."""
        transport = self._transport()
        mod = self._usp()
        client = mod.UspClient(transport)
        try:
            client.connect()
        except mod.UspTimeout as exc:
            raise HelperError("timeout", f"the router did not respond ({exc})") from exc
        except (ConnectionError, OSError) as exc:
            raise HelperError("failed", f"could not reach the router: {exc}") from exc
        return client

    def _call(self, fn):
        """Run ``fn(client)`` inside a short-lived USP session, translating
        USP-level errors to HelperError."""
        mod = self._usp()
        client = self._client()
        try:
            return fn(client)
        except mod.UspTimeout as exc:
            raise HelperError("timeout", f"the router did not respond ({exc})") from exc
        except mod.UspError as exc:
            raise HelperError("failed", f"router rejected the request: {exc}") from exc
        finally:
            client.close()

    # ------------------------------------------------------------ reads
    def status(self) -> dict[str, Any]:
        """Device info and reachability. Never raises for a transport problem —
        an unreachable router is a normal state the card shows inline."""
        cfg = self.config_get()
        if not cfg["configured"]:
            return {"configured": False, "reachable": False}
        try:
            info = self._call(lambda c: _deviceinfo_view(c.get([DEVICE_INFO])))
        except HelperError as exc:
            return {"configured": True, "reachable": False, "error": exc.message}
        return {"configured": True, "reachable": True, **info}

    def clients(self) -> dict[str, Any]:
        flat = self._call(lambda c: c.get([HOSTS]))
        hosts = [_host_view(i, d) for i, d in _group_by_instance(flat, HOSTS).items()]
        hosts = [h for h in hosts if h["mac"]]
        hosts.sort(key=lambda h: (not h["active"], h["hostname"].lower()))
        return {"clients": hosts, "count": len(hosts)}

    def wifi(self) -> dict[str, Any]:
        flat = self._call(lambda c: c.get([WIFI_RADIO, WIFI_SSID]))
        radios = [
            _radio_view(i, d) for i, d in _group_by_instance(flat, WIFI_RADIO).items()
        ]
        ssids = [
            _ssid_view(i, d) for i, d in _group_by_instance(flat, WIFI_SSID).items()
        ]
        # Label each SSID with its radio's band (SSID.LowerLayers -> Radio.<n>).
        band_by_radio = {r["index"]: r["band"] for r in radios}
        for s in ssids:
            m = re.search(r"Radio\.(\d+)", s.get("radio_ref") or "")
            if m:
                s["band"] = band_by_radio.get(int(m.group(1)), "")
        return {"radios": radios, "ssids": ssids}

    def portmappings(self) -> dict[str, Any]:
        flat = self._call(lambda c: c.get([NAT_PORT_MAPPING]))
        maps = [
            _portmapping_view(i, d)
            for i, d in _group_by_instance(flat, NAT_PORT_MAPPING).items()
        ]
        return {"portmappings": maps}

    # ------------------------------------------------------------ controls
    def reboot(self) -> dict[str, Any]:
        # Fire-and-forget: the reboot drops the connection before it would reply.
        self._call(lambda c: c.operate(CMD_REBOOT, send_resp=False))
        return {"ok": True, "rebooting": True}

    def set_ssid_enabled(self, index: int, enabled: bool) -> dict[str, Any]:
        self._call(
            lambda c: c.set(f"{WIFI_SSID}{index}.", {"Enable": "1" if enabled else "0"})
        )
        return {"ok": True}

    def set_radio_enabled(self, index: int, enabled: bool) -> dict[str, Any]:
        self._call(
            lambda c: c.set(
                f"{WIFI_RADIO}{index}.", {"Enable": "1" if enabled else "0"}
            )
        )
        return {"ok": True}

    def set_ssid_name(self, index: int, name: str) -> dict[str, Any]:
        if not 1 <= len(name) <= 32:
            raise HelperError("invalid", "SSID must be 1–32 characters")
        self._call(lambda c: c.set(f"{WIFI_SSID}{index}.", {"SSID": name}))
        return {"ok": True}

    @staticmethod
    def _ap_index_for_ssid(client, ssid_index: int) -> int | None:
        """The AccessPoint whose SSIDReference points at Device.WiFi.SSID.<n>.

        On a multi-band hub the AccessPoint and SSID index numbers do not line
        up, so the passphrase must be set on the resolved AccessPoint, not on
        the SSID's own index."""
        flat = client.get(["Device.WiFi.AccessPoint."])
        for idx, d in _group_by_instance(flat, "Device.WiFi.AccessPoint.").items():
            ref = _first(d, "SSIDReference", "SSID")
            m = re.search(r"SSID\.(\d+)", ref)
            if m and int(m.group(1)) == ssid_index:
                return idx
        return None

    def set_wifi_passphrase(self, ssid_index: int, passphrase: str) -> dict[str, Any]:
        """Set the WPA passphrase for the network at Device.WiFi.SSID.<ssid_index>
        by resolving its AccessPoint first."""
        if not 8 <= len(passphrase) <= 63:
            raise HelperError("invalid", "passphrase must be 8–63 characters")

        def op(c) -> None:
            ap = self._ap_index_for_ssid(c, ssid_index)
            if ap is None:
                raise HelperError(
                    "invalid", "could not find the access point for that network"
                )
            c.set(
                f"Device.WiFi.AccessPoint.{ap}.Security.",
                {"KeyPassphrase": passphrase},
            )

        self._call(op)
        return {"ok": True}

    def port_forward_add(
        self,
        external_port: int,
        internal_ip: str,
        internal_port: int,
        protocol: str = "TCP",
        description: str = "",
    ) -> dict[str, Any]:
        if not 1 <= external_port <= 65535 or not 1 <= internal_port <= 65535:
            raise HelperError("invalid", "ports must be 1–65535")
        if protocol not in _PROTOCOLS:
            raise HelperError("invalid", "protocol must be TCP or UDP")
        if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", internal_ip):
            raise HelperError("invalid", "internal client must be an IPv4 address")
        path = self._call(
            lambda c: c.add(
                NAT_PORT_MAPPING,
                {
                    "ExternalPort": str(external_port),
                    "InternalPort": str(internal_port),
                    "InternalClient": internal_ip,
                    "Protocol": protocol,
                    "Description": description[:64],
                    "Enable": "1",
                },
            )
        )
        return {"ok": True, "path": path}

    def port_forward_delete(self, index: int) -> dict[str, Any]:
        self._call(lambda c: c.delete([f"{NAT_PORT_MAPPING}{index}."]))
        return {"ok": True}
