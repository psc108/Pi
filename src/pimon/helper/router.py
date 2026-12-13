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

import contextlib
import datetime
import json
import re
import time
import uuid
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
IP_INTERFACE = "Device.IP.Interface."
FW = "Device.Firewall."
FW_SYNFLOOD = "Device.Firewall.X_BT-COM_DoS.Synflood."
FW_PORTCLAMP = "Device.Firewall.X_BT-COM_PortClamping."
# Per-device internet blocks are Drop rules in the forwarding chain (Chain 1 on
# BT/EE hubs), tagged pimon-block:<MAC>.
FW_BLOCK_CHAIN = 1
FW_RULE_TABLE = f"Device.Firewall.Chain.{FW_BLOCK_CHAIN}.Rule."
DHCP_RESV = "Device.DHCPv4.Server.Pool.1.StaticAddress."
CMD_REBOOT = "Device.Reboot()"

# Config subtrees captured in a snapshot (settings + a little context).
_CONFIG_PATHS = (
    DEVICE_INFO,
    FW,
    NAT_PORT_MAPPING,
    "Device.DHCPv4.Server.",
    "Device.DNS.",
    "Device.RouterAdvertisement.",
    WIFI_RADIO,
    WIFI_SSID,
    "Device.WiFi.AccessPoint.",
)
# Firewall rule fields surfaced / accepted.
_RULE_FIELDS = (
    "Order",
    "Enable",
    "Status",
    "Target",
    "Protocol",
    "SourceInterface",
    "SourceIP",
    "SourceMask",
    "DestInterface",
    "DestIP",
    "DestMask",
    "SourcePort",
    "DestPort",
    "IPVersion",
    "Description",
)
_RULE_SIG_FIELDS = (
    "Description",
    "Target",
    "SourceIP",
    "DestIP",
    "SourceInterface",
    "DestInterface",
    "Protocol",
    "DestPort",
)
# pimon's own rule tags; HouseSentinel's legacy tags are still recognised so
# rules it left on the hub aren't mistaken for untouchable system rules.
_TAG_BLOCK = "pimon-block:"
_TAG_CUSTOM = "pimon:"
_LEGACY_BLOCK = "HS-block:"
_LEGACY_CUSTOM = "HS:"
_BACKUP_RE = re.compile(r"^hub-\d{8}-\d{6}\.json$")
_MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")

_SCOPES = ("admin", "open")
_PROTOCOLS = ("TCP", "UDP")
_FW_TARGETS = ("Accept", "Drop", "Reject", "Return")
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


def _rule_kind(desc: str) -> str:
    """How a firewall rule is classified for the UI: access (a per-device block
    rule), custom (added here), or system (hub Defaults / UPnP — editing needs
    an explicit advanced confirm)."""
    if desc.startswith((_TAG_BLOCK, _LEGACY_BLOCK)):
        return "access"
    if desc.startswith((_TAG_CUSTOM, _LEGACY_CUSTOM)):
        return "custom"
    return "system"


def _rule_managed(desc: str) -> bool:
    return _rule_kind(desc) in ("access", "custom")


def _rule_sig(d: dict[str, str]) -> tuple:
    return tuple(d.get(f, "") for f in _RULE_SIG_FIELDS)


def _norm_mac(mac: str) -> str:
    m = (mac or "").strip().upper().replace("-", ":")
    if not _MAC_RE.match(m):
        raise HelperError("invalid", "not a MAC address (expected aa:bb:cc:dd:ee:ff)")
    return m


def _norm_days(days: str) -> str:
    """Normalise a weekday spec to sorted, deduped comma digits 0(Mon)-6(Sun).
    Empty means every day."""
    out = sorted(
        {int(d) for d in str(days).split(",") if d.strip() != "" and 0 <= int(d) <= 6}
    )
    return ",".join(str(d) for d in out)


def _parse_hhmm(value: str | int) -> int:
    """Accept 'HH:MM' or minutes-from-midnight; return 0-1439."""
    if isinstance(value, int):
        minute = value
    elif ":" in str(value):
        h, m = str(value).split(":", 1)
        minute = int(h) * 60 + int(m)
    else:
        minute = int(value)
    if not 0 <= minute <= 1439:
        raise HelperError("invalid", "time must be between 00:00 and 23:59")
    return minute


def _schedule_active(
    days: str, start_min: int, end_min: int, now: datetime.datetime | None = None
) -> bool:
    """Is this recurring window active at `now`? Windows that wrap past midnight
    (end < start) carry their morning part into the day the window started."""
    now = now or datetime.datetime.now()
    minute = now.hour * 60 + now.minute
    day = now.weekday()  # Mon=0 .. Sun=6
    days_set = {int(d) for d in str(days).split(",") if d.strip() != ""}
    everyday = not days_set
    if start_min == end_min:
        return False
    if start_min < end_min:
        return (everyday or day in days_set) and start_min <= minute < end_min
    # wraps midnight: evening part today, morning part belongs to the day
    # whose window started yesterday.
    if (everyday or day in days_set) and minute >= start_min:
        return True
    return bool((everyday or ((day - 1) % 7) in days_set) and minute < end_min)


def _find_iface(flat: dict[str, str], name: str) -> int | None:
    """Index of the Device.IP.Interface.<i> whose Name == name (e.g. lan/wan)."""
    for idx, d in _group_by_instance(flat, IP_INTERFACE).items():
        if d.get("Name") == name:
            return idx
    return None


def _host_addresses(client) -> dict[str, dict[str, list[str]]]:
    """MAC -> {'v4': [...], 'v6': [global addrs...]} from the current Hosts.
    Link-local v6 (fe80::) is skipped — only globally routable addresses are
    worth a Drop rule."""
    flat = client.get([HOSTS])
    out: dict[str, dict[str, list[str]]] = {}
    for _idx, d in _group_by_instance(flat, HOSTS).items():
        mac = _first(d, "PhysAddress", "MACAddress").upper()
        if not mac:
            continue
        v4: list[str] = []
        v6: list[str] = []
        primary = _first(d, "IPAddress", "IPv4Address.1.IPAddress")
        if primary and primary != "0.0.0.0":
            v4.append(primary)
        for k, v in d.items():
            if not v or v == "0.0.0.0":
                continue
            if re.match(r"IPv4Address\.\d+\.IPAddress$", k) and v not in v4:
                v4.append(v)
            elif (
                re.match(r"IPv6Address\.\d+\.IPAddress$", k)
                and not v.lower().startswith("fe80")
                and v not in v6
            ):
                v6.append(v)
        out[mac] = {"v4": v4, "v6": v6}
    return out


def _existing_block_rules(client) -> list[tuple[int, str, str]]:
    """Our Drop rules as (rule_index, MAC, SourceIP)."""
    flat = client.get([FW_RULE_TABLE])
    rules: dict[int, dict[str, str]] = {}
    pat = re.compile(rf"{re.escape(FW_RULE_TABLE)}(\d+)\.(Description|SourceIP)$")
    for k, v in flat.items():
        m = pat.match(k)
        if m:
            rules.setdefault(int(m.group(1)), {})[m.group(2)] = v
    out = []
    for i, r in rules.items():
        desc = r.get("Description", "")
        if desc.startswith(_TAG_BLOCK):
            out.append((i, desc[len(_TAG_BLOCK) :].upper(), r.get("SourceIP", "")))
    return out


def _existing_reservations(client) -> dict[str, tuple[int, str]]:
    """MAC -> (index, ip) for every DHCP StaticAddress entry on the hub."""
    flat = client.get([DHCP_RESV])
    rows: dict[int, dict[str, str]] = {}
    pat = re.compile(rf"{re.escape(DHCP_RESV)}(\d+)\.(Chaddr|Yiaddr)$")
    for k, v in flat.items():
        m = pat.match(k)
        if m:
            rows.setdefault(int(m.group(1)), {})[m.group(2)] = v
    return {
        r.get("Chaddr", "").upper(): (i, r.get("Yiaddr", ""))
        for i, r in rows.items()
        if r.get("Chaddr")
    }


def _add_block_rule(client, mac: str, ip: str, ver: int, lan: int, wan: int) -> None:
    mask = f"{ip}/128" if ver == 6 else f"{ip}/32"
    client.add(
        FW_RULE_TABLE,
        {
            "Enable": "1",
            "Order": "1",
            "Target": "Drop",
            "SourceInterface": f"Device.IP.Interface.{lan}",
            "SourceIP": ip,
            "SourceMask": mask,
            "DestInterface": f"Device.IP.Interface.{wan}",
            "IPVersion": str(ver),
            "Description": f"{_TAG_BLOCK}{mac}",
        },
    )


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
        st = self._read_state()
        now = time.time()
        eff = self._effective(st, now)
        for h in hosts:
            mac = h["mac"]
            h["blocked"] = mac in st["blocked"]
            h["block_reason"] = eff.get(mac, "")
            pu = st["pauses"].get(mac)
            h["paused_until"] = pu if pu and pu > now else None
        hosts.sort(key=lambda h: (not h["active"], h["hostname"].lower()))
        # The poller reconciles each cadence only when there is intent to maintain.
        reconcile_due = bool(st["blocked"] or st["schedules"] or eff)
        return {
            "clients": hosts,
            "count": len(hosts),
            "blocked_count": len(st["blocked"]),
            "effective_count": len(eff),
            "reconcile_due": reconcile_due,
        }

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

    # ------------------------------------------------------------ firewall
    @staticmethod
    def _iface_names(client) -> dict[str, str]:
        """{'Device.IP.Interface.1': 'lan', ...} for friendly display."""
        flat = client.get([IP_INTERFACE])
        out: dict[str, str] = {}
        for idx, d in _group_by_instance(flat, IP_INTERFACE).items():
            name = d.get("Name")
            if name:
                out[f"Device.IP.Interface.{idx}"] = name
        return out

    @staticmethod
    def _parse_firewall(flat: dict[str, str], ifaces: dict[str, str]) -> dict[str, Any]:
        chains: dict[int, dict[str, Any]] = {}
        for k, v in flat.items():
            m = re.match(r"Device\.Firewall\.Chain\.(\d+)\.Rule\.(\d+)\.(.+)", k)
            if m:
                ci, ri, field = int(m.group(1)), int(m.group(2)), m.group(3)
                ch = chains.setdefault(
                    ci, {"idx": ci, "creator": "", "enable": 1, "rules": {}}
                )
                ch["rules"].setdefault(ri, {"idx": ri})[field] = v
                continue
            m = re.match(r"Device\.Firewall\.Chain\.(\d+)\.(Creator|Enable)$", k)
            if m:
                ci = int(m.group(1))
                ch = chains.setdefault(
                    ci, {"idx": ci, "creator": "", "enable": 1, "rules": {}}
                )
                if m.group(2) == "Creator":
                    ch["creator"] = v
                else:
                    ch["enable"] = _as_int(v)

        out_chains = []
        for ci in sorted(chains):
            ch = chains[ci]
            rules = []
            for ri in sorted(ch["rules"]):
                r = ch["rules"][ri]
                r["chain"] = ci
                r["kind"] = _rule_kind(r.get("Description", ""))
                r["src_iface_name"] = ifaces.get(r.get("SourceInterface", ""), "")
                r["dst_iface_name"] = ifaces.get(r.get("DestInterface", ""), "")
                rules.append(r)
            rules.sort(key=lambda r: _as_int(r.get("Order", "0")))
            out_chains.append(
                {
                    "idx": ci,
                    "creator": ch["creator"],
                    "enable": ch["enable"],
                    "rules": rules,
                }
            )
        return {
            "chains": out_chains,
            "security": {
                "synflood": _as_bool(flat.get(FW_SYNFLOOD + "Enable", "0")),
                "portclamping": _as_bool(flat.get(FW_PORTCLAMP + "Enable", "0")),
            },
        }

    def firewall(self) -> dict[str, Any]:
        def op(c):
            flat = c.get([FW])
            ifaces = self._iface_names(c)
            view = self._parse_firewall(flat, ifaces)
            view["interfaces"] = ifaces
            return view

        return self._call(op)

    def set_firewall_security(
        self, synflood: bool | None = None, portclamping: bool | None = None
    ) -> dict[str, Any]:
        def op(c) -> None:
            if synflood is not None:
                c.set(FW_SYNFLOOD, {"Enable": "1" if synflood else "0"})
            if portclamping is not None:
                c.set(FW_PORTCLAMP, {"Enable": "1" if portclamping else "0"})

        self._call(op)
        return {"ok": True}

    @staticmethod
    def _clean_rule(params: dict[str, Any]) -> dict[str, str]:
        return {k: str(v) for k, v in params.items() if k in _RULE_FIELDS and v != ""}

    def firewall_add_rule(self, chain: int, params: dict[str, Any]) -> dict[str, Any]:
        clean = self._clean_rule(params)
        if clean.get("Target", "") not in _FW_TARGETS:
            raise HelperError("invalid", f"Target must be one of {_FW_TARGETS}")
        # Tag rules added here so they read back as 'custom', not 'system'.
        desc = clean.get("Description", "")
        if not _rule_managed(desc):
            clean["Description"] = f"{_TAG_CUSTOM} {desc}".strip()[:63]
        path = self._call(
            lambda c: c.add(f"Device.Firewall.Chain.{chain}.Rule.", clean)
        )
        return {"ok": True, "path": path}

    def firewall_set_rule(
        self, chain: int, index: int, params: dict[str, Any]
    ) -> dict[str, Any]:
        clean = {k: str(v) for k, v in params.items() if k in _RULE_FIELDS}
        if not clean:
            raise HelperError("invalid", "no settable rule fields given")
        self._call(
            lambda c: c.set(f"Device.Firewall.Chain.{chain}.Rule.{index}.", clean)
        )
        return {"ok": True}

    def firewall_delete_rule(self, chain: int, index: int) -> dict[str, Any]:
        self._call(lambda c: c.delete([f"Device.Firewall.Chain.{chain}.Rule.{index}."]))
        return {"ok": True}

    # ------------------------------------------------------------ backups
    def _backup_dir(self) -> Path:
        d = self.cfg.state_dir / "backups"
        d.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            d.chmod(0o700)
        return d

    def backup_create(self) -> dict[str, Any]:
        """Read the config subtrees over USP and write a timestamped JSON
        snapshot (0600 — it can contain Wi-Fi passphrases, so it never leaves
        the helper)."""

        def op(c) -> dict[str, str]:
            data: dict[str, str] = {}
            for p in _CONFIG_PATHS:
                data.update(c.get([p]))
            return data

        data = self._call(op)
        meta = {
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "serial": str(self._read_config().get("serial", "")),
            "model": data.get("Device.DeviceInfo.ModelName", ""),
            "firmware": data.get("Device.DeviceInfo.SoftwareVersion", ""),
            "param_count": len(data),
        }
        name = f"hub-{time.strftime('%Y%m%d-%H%M%S')}.json"
        path = self._backup_dir() / name
        path.write_text(json.dumps({"meta": meta, "params": data}, indent=2))
        path.chmod(0o600)
        self._prune_backups()
        return {"ok": True, "file": name, **meta}

    def _prune_backups(self) -> None:
        files = sorted(self._backup_dir().glob("hub-*.json"), reverse=True)
        for f in files[self.cfg.backups_keep :]:
            f.unlink(missing_ok=True)

    def backup_list(self) -> dict[str, Any]:
        out = []
        for f in sorted(self._backup_dir().glob("hub-*.json"), reverse=True):
            try:
                meta = json.loads(f.read_text()).get("meta", {})
            except (OSError, ValueError):
                meta = {}
            out.append({"file": f.name, "size": f.stat().st_size, **meta})
        return {"backups": out}

    def _load_backup(self, filename: str) -> dict[str, Any]:
        if not _BACKUP_RE.match(filename):
            raise HelperError("invalid", "not a snapshot file name")
        path = self._backup_dir() / filename
        if not path.exists():
            raise HelperError("not_found", "no such snapshot")
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise HelperError("failed", f"snapshot unreadable: {exc}") from exc

    @staticmethod
    def _parse_fw_rules(
        params: dict[str, str],
    ) -> dict[tuple[int, int], dict[str, str]]:
        rules: dict[tuple[int, int], dict[str, str]] = {}
        for k, v in params.items():
            m = re.match(r"Device\.Firewall\.Chain\.(\d+)\.Rule\.(\d+)\.(.+)", k)
            if m:
                rules.setdefault((int(m.group(1)), int(m.group(2))), {})[m.group(3)] = v
        return rules

    def backup_restore_firewall(
        self, filename: str, apply: bool = False
    ) -> dict[str, Any]:
        """Plan (and optionally apply) a scoped firewall restore from a snapshot:
        the security toggles, system-rule Enable states (by index, never
        structure), and pimon/HouseSentinel-managed rules (matched by
        signature). System rules that are missing live are reported, never
        auto-recreated, so the restore cannot break the baseline."""
        doc = self._load_backup(filename)
        saved = doc.get("params", {})
        snap_rules = self._parse_fw_rules(saved)
        snap_syn = _as_bool(saved.get(FW_SYNFLOOD + "Enable", "0"))
        snap_clamp = _as_bool(saved.get(FW_PORTCLAMP + "Enable", "0"))

        live = self.firewall()
        live_rules = {
            (r["chain"], r["idx"]): r for ch in live["chains"] for r in ch["rules"]
        }

        plan: list[dict[str, Any]] = []
        warnings: list[str] = []

        if live["security"]["synflood"] != snap_syn:
            plan.append({"kind": "security", "name": "synflood", "to": snap_syn})
        if live["security"]["portclamping"] != snap_clamp:
            plan.append({"kind": "security", "name": "portclamping", "to": snap_clamp})

        for (ch, idx), sr in snap_rules.items():
            if _rule_managed(sr.get("Description", "")):
                continue
            lr = live_rules.get((ch, idx))
            if lr and str(lr.get("Enable", "")) != str(sr.get("Enable", "")):
                plan.append(
                    {
                        "kind": "set_enable",
                        "chain": ch,
                        "idx": idx,
                        "to": sr.get("Enable"),
                        "desc": sr.get("Description", ""),
                    }
                )
            elif lr is None:
                warnings.append(
                    f"system rule chain {ch} #{idx} "
                    f"({sr.get('Description') or sr.get('Target')}) "
                    "in backup is missing live — not auto-recreated"
                )

        snap_m = {
            _rule_sig(v): (ch, v)
            for (ch, idx), v in snap_rules.items()
            if _rule_managed(v.get("Description", ""))
        }
        live_m = {
            _rule_sig(r): (r["chain"], r["idx"], r)
            for (ch, idx), r in live_rules.items()
            if _rule_managed(r.get("Description", ""))
        }
        for sig, (ch, idx, r) in live_m.items():
            if sig not in snap_m:
                plan.append(
                    {
                        "kind": "delete",
                        "chain": ch,
                        "idx": idx,
                        "desc": r.get("Description", ""),
                    }
                )
        for sig, (ch, v) in snap_m.items():
            if sig not in live_m:
                plan.append(
                    {
                        "kind": "add",
                        "chain": ch,
                        "rule": v,
                        "desc": v.get("Description", ""),
                    }
                )

        if apply:
            self._apply_firewall_plan(plan)

        return {
            "applied": apply,
            "changes": len(plan),
            "plan": plan,
            "warnings": warnings,
            "backup": doc.get("meta", {}),
        }

    def _apply_firewall_plan(self, plan: list[dict[str, Any]]) -> None:
        for step in plan:
            k = step["kind"]
            if k == "security":
                self.set_firewall_security(**{step["name"]: step["to"]})
            elif k == "set_enable":
                self.firewall_set_rule(
                    step["chain"], step["idx"], {"Enable": str(step["to"])}
                )
            elif k == "delete":
                self.firewall_delete_rule(step["chain"], step["idx"])
            elif k == "add":
                fields = {f: v for f, v in step["rule"].items() if f in _RULE_FIELDS}
                self.firewall_add_rule(step["chain"], fields)

    # ------------------------------------------------- per-device blocking
    # Blocking is intent-driven: the local block store holds three kinds of
    # intent — a manual block (indefinite), a timed pause (block until an
    # epoch), and recurring schedules (block during a weekly window). reconcile()
    # computes the set of MACs that should be blocked *right now* and makes the
    # hub's firewall match by adding/removing Drop rules for each device's
    # *current* addresses (refreshed each run, so DHCP changes and rotating
    # privacy IPv6 are followed). A DHCP reservation is pinned for the stable
    # managed set (manual + scheduled, not transient pauses) so IPv4 stays put.
    # The hub poller calls reconcile() each router cadence, so schedules apply
    # and elapsed pauses lift automatically; block/unblock/pause reconcile at
    # once, and the UI also offers an explicit "re-apply".
    def _blocks_path(self) -> Path:
        return self.cfg.state_dir / "blocks.json"

    def _read_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self._blocks_path().read_text())
        except (OSError, ValueError):
            data = {}
        pauses: dict[str, int] = {}
        for k, v in (data.get("pauses") or {}).items():
            with contextlib.suppress(ValueError, TypeError):
                pauses[str(k).upper()] = int(v)
        schedules = [s for s in (data.get("schedules") or []) if isinstance(s, dict)]
        return {
            "blocked": {str(m).upper() for m in data.get("blocked", [])},
            "reservations": {
                str(k).upper(): str(v)
                for k, v in (data.get("reservations") or {}).items()
            },
            "pauses": pauses,
            "schedules": schedules,
        }

    def _write_state(self, st: dict[str, Any]) -> None:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        path = self._blocks_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "blocked": sorted(st["blocked"]),
                    "reservations": st["reservations"],
                    "pauses": {k: st["pauses"][k] for k in sorted(st["pauses"])},
                    "schedules": st["schedules"],
                },
                indent=2,
            )
        )
        tmp.chmod(0o600)
        tmp.replace(path)

    def _effective(self, st: dict[str, Any], now: float) -> dict[str, str]:
        """MAC -> reason ('manual' | 'paused' | 'schedule') for every device
        that should be blocked at `now`. Manual wins, then pause, then schedule."""
        eff: dict[str, str] = {}
        when = datetime.datetime.fromtimestamp(now)
        for s in st["schedules"]:
            if not s.get("enabled", True):
                continue
            if _schedule_active(
                str(s.get("days", "")),
                int(s.get("start_min", 0)),
                int(s.get("end_min", 0)),
                when,
            ):
                eff[str(s.get("mac", "")).upper()] = "schedule"
        for mac, until in st["pauses"].items():
            if until > now:
                eff[mac] = "paused"
        for mac in st["blocked"]:
            eff[mac] = "manual"
        eff.pop("", None)
        return eff

    def blocks_list(self) -> dict[str, Any]:
        st = self._read_state()
        now = time.time()
        pauses = {m: u for m, u in st["pauses"].items() if u > now}
        return {
            "blocked": sorted(st["blocked"]),
            "pauses": pauses,
            "schedules": st["schedules"],
            "effective": sorted(self._effective(st, now)),
        }

    def block_client(self, mac: str) -> dict[str, Any]:
        mac = _norm_mac(mac)
        st = self._read_state()
        st["blocked"].add(mac)
        st["pauses"].pop(mac, None)  # a manual block supersedes any pause
        self._write_state(st)
        return self.reconcile()

    def unblock_client(self, mac: str) -> dict[str, Any]:
        mac = _norm_mac(mac)
        st = self._read_state()
        st["blocked"].discard(mac)
        st["pauses"].pop(mac, None)  # Unblock also lifts a pause
        self._write_state(st)
        return self.reconcile()

    def pause_client(self, mac: str, minutes: int) -> dict[str, Any]:
        mac = _norm_mac(mac)
        if not 1 <= int(minutes) <= 7 * 24 * 60:
            raise HelperError("invalid", "pause minutes must be between 1 and 10080")
        st = self._read_state()
        st["pauses"][mac] = int(time.time() + int(minutes) * 60)
        self._write_state(st)
        return self.reconcile()

    def schedule_add(
        self, mac: str, days: str, start: str | int, end: str | int, label: str = ""
    ) -> dict[str, Any]:
        mac = _norm_mac(mac)
        start_min = _parse_hhmm(start)
        end_min = _parse_hhmm(end)
        if start_min == end_min:
            raise HelperError("invalid", "schedule start and end must differ")
        st = self._read_state()
        st["schedules"].append(
            {
                "id": uuid.uuid4().hex[:8],
                "mac": mac,
                "days": _norm_days(days),
                "start_min": start_min,
                "end_min": end_min,
                "enabled": True,
                "label": str(label)[:60],
            }
        )
        self._write_state(st)
        return self.reconcile()

    def schedule_delete(self, schedule_id: str) -> dict[str, Any]:
        st = self._read_state()
        st["schedules"] = [s for s in st["schedules"] if s.get("id") != schedule_id]
        self._write_state(st)
        return self.reconcile()

    def schedule_set_enabled(self, schedule_id: str, enabled: bool) -> dict[str, Any]:
        st = self._read_state()
        found = False
        for s in st["schedules"]:
            if s.get("id") == schedule_id:
                s["enabled"] = bool(enabled)
                found = True
        if not found:
            raise HelperError("not_found", "no schedule with that id")
        self._write_state(st)
        return self.reconcile()

    def reconcile(self) -> dict[str, Any]:
        """Make the hub's firewall + reservations match the block store's
        *effective* state now (manual + active pauses + active schedules)."""
        st = self._read_state()
        now = time.time()
        # Drop elapsed pauses so the store does not grow stale entries.
        st["pauses"] = {m: u for m, u in st["pauses"].items() if u > now}
        eff = self._effective(st, now)
        blocked = set(eff)
        # Reservations pin only the stable managed set, not transient pauses.
        stable = set(st["blocked"]) | {
            str(s.get("mac", "")).upper()
            for s in st["schedules"]
            if s.get("enabled", True)
        }
        stable.discard("")

        def op(c) -> dict[str, Any]:
            ipi = c.get([IP_INTERFACE])
            lan = _find_iface(ipi, "lan")
            wan = _find_iface(ipi, "wan") or _find_iface(ipi, "lte")
            if lan is None or wan is None:
                raise HelperError(
                    "failed", "could not resolve the LAN/WAN interfaces on the router"
                )
            addrs = _host_addresses(c)

            desired: set[tuple[str, str, int]] = set()
            for mac in blocked:
                a = addrs.get(mac, {"v4": [], "v6": []})
                desired |= {(mac, ip, 4) for ip in a["v4"]}
                desired |= {(mac, ip, 6) for ip in a["v6"]}
            desired_pairs = {(mac, ip) for mac, ip, _ in desired}

            existing = _existing_block_rules(c)
            existing_pairs = {(mac, ip) for _, mac, ip in existing}

            added = removed = 0
            for mac, ip, ver in desired:
                if (mac, ip) not in existing_pairs:
                    _add_block_rule(c, mac, ip, ver, lan, wan)
                    added += 1
            for idx, mac, ip in existing:
                if (mac, ip) not in desired_pairs:
                    c.delete([f"{FW_RULE_TABLE}{idx}."])
                    removed += 1

            r_add, r_rem = self._reconcile_reservations(
                c, stable, st["reservations"], addrs
            )
            return {
                "blocked": len(blocked),
                "added": added,
                "removed": removed,
                "reservations_added": r_add,
                "reservations_removed": r_rem,
                "unresolved": sorted(m for m in blocked if not addrs.get(m)),
            }

        summary = self._call(op)
        # Persist reservation bookkeeping + the pause expiry done above.
        self._write_state(st)
        return {"ok": True, **summary}

    def _reconcile_reservations(
        self, client, blocked: set[str], resv: dict[str, str], addrs: dict
    ) -> tuple[int, int]:
        """Pin a DHCP reservation for each device in the stable managed set
        (keeping its IPv4 stable) and drop reservations pimon made for devices
        no longer managed. Only reservations pimon created (tracked in resv) are
        ever removed. Best-effort: a reservation failure never fails the block."""
        live = _existing_reservations(client)
        added = removed = 0
        for mac in blocked:
            ip = (addrs.get(mac, {}).get("v4") or [""])[0]
            if not ip or mac in live:
                continue  # unknown IP, or the hub already has a reservation
            try:
                client.add(DHCP_RESV, {"Enable": "1", "Chaddr": mac, "Yiaddr": ip})
            except Exception:  # noqa: BLE001 - reservations are best-effort
                continue
            resv[mac] = ip
            added += 1
        for mac in list(resv):
            if mac in blocked:
                continue
            if mac in live:
                with contextlib.suppress(Exception):
                    client.delete([f"{DHCP_RESV}{live[mac][0]}."])
            resv.pop(mac, None)
            removed += 1
        return added, removed
