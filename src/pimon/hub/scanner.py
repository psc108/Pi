"""Network scanner for discovering Raspberry Pi devices.

Uses nmap to perform a ping sweep of the local network, then filters results
to devices with Raspberry Pi Foundation MAC address prefixes (OUI).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import shutil
import socket
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("pimon.hub.scanner")

# Raspberry Pi Foundation OUI prefixes (first 3 octets of MAC address)
# https://maclookup.app/vendors/raspberry-pi-foundation
PI_OUI_PREFIXES = frozenset(
    {
        "b8:27:eb",  # Original Pi Foundation
        "dc:a6:32",  # Pi Foundation (Pi 4, etc.)
        "e4:5f:01",  # Pi Foundation (newer devices)
        "d8:3a:dd",  # Pi Foundation (CM4, Pi 5, etc.)
        "2c:cf:67",  # Pi Foundation (recent allocation)
    }
)


@dataclass
class DiscoveredDevice:
    """A device discovered on the network."""

    ip: str
    mac: str | None
    hostname: str | None
    vendor: str | None
    is_pi: bool
    agent_port_open: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ip": self.ip,
            "mac": self.mac,
            "hostname": self.hostname,
            "vendor": self.vendor,
            "is_pi": self.is_pi,
            "agent_port_open": self.agent_port_open,
        }


def _get_local_subnets() -> tuple[list[str], str]:
    """Get the local network subnets to scan.

    Returns a tuple of (subnets, method) where subnets is a list of CIDR
    notation subnets and method describes how they were detected.
    """
    subnets = []

    # Try netifaces first (if installed)
    try:
        import netifaces

        for iface in netifaces.interfaces():
            if iface.startswith("lo"):
                continue
            addrs = netifaces.ifaddresses(iface).get(netifaces.AF_INET, [])
            for addr in addrs:
                ip = addr.get("addr")
                netmask = addr.get("netmask")
                if ip and netmask and not ip.startswith("127."):
                    network = ipaddress.IPv4Network(f"{ip}/{netmask}", strict=False)
                    subnets.append(str(network))
        if subnets:
            log.info("Detected subnets via netifaces: %s", subnets)
            return subnets, "netifaces"
    except ImportError:
        log.debug("netifaces not installed, trying ip command")

    # Linux fallback: parse 'ip addr' output
    import subprocess

    # Find ip command - might not be in PATH for systemd services
    ip_cmd = shutil.which("ip") or "/usr/sbin/ip"
    try:
        result = subprocess.run(
            [ip_cmd, "-o", "-4", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        log.debug("ip addr output: %s", result.stdout)
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n"):
                # Format: "2: eth0    inet 192.168.1.100/24 brd 192.168.1.255 ..."
                parts = line.split()
                if len(parts) >= 4 and parts[2] == "inet":
                    cidr = parts[3]  # e.g. "192.168.1.100/24"
                    if "/" in cidr:
                        try:
                            addr = ipaddress.IPv4Interface(cidr)
                            if not addr.ip.is_loopback:
                                subnets.append(str(addr.network))
                        except ValueError:
                            continue
        if subnets:
            log.info("Detected subnets via ip command: %s", subnets)
            return subnets, "ip_command"
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        log.warning("ip command failed: %s", e)

    # Final fallback: try socket method
    try:
        hostname = socket.gethostname()
        ip = socket.gethostbyname(hostname)
        log.debug("Socket hostname=%s ip=%s", hostname, ip)
        if not ip.startswith("127."):
            parts = ip.split(".")
            subnets.append(f"{parts[0]}.{parts[1]}.{parts[2]}.0/24")
            log.info("Detected subnets via socket: %s", subnets)
            return subnets, "socket"
    except socket.gaierror as e:
        log.warning("Socket method failed: %s", e)

    return subnets, "none"


def get_subnet_diagnostic() -> dict[str, Any]:
    """Return diagnostic info about subnet detection."""
    import subprocess

    diag: dict[str, Any] = {"netifaces_available": False, "ip_command_output": None}

    try:
        import netifaces

        diag["netifaces_available"] = True
        diag["netifaces_interfaces"] = netifaces.interfaces()
    except ImportError:
        pass

    ip_cmd = shutil.which("ip") or "/usr/sbin/ip"
    diag["ip_command_path"] = ip_cmd
    try:
        result = subprocess.run(
            [ip_cmd, "-o", "-4", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        diag["ip_command_output"] = result.stdout
        diag["ip_command_returncode"] = result.returncode
        diag["ip_command_stderr"] = result.stderr
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        diag["ip_command_error"] = str(e)

    subnets, method = _get_local_subnets()
    diag["detected_subnets"] = subnets
    diag["detection_method"] = method

    return diag


def _is_pi_mac(mac: str | None) -> bool:
    """Check if a MAC address belongs to a Raspberry Pi."""
    if not mac:
        return False
    prefix = mac.lower()[:8]
    return prefix in PI_OUI_PREFIXES


def _parse_nmap_xml(xml_data: str) -> list[DiscoveredDevice]:
    """Parse nmap XML output into a list of discovered devices."""
    devices = []
    try:
        root = ET.fromstring(xml_data)
        for host in root.findall(".//host"):
            status = host.find("status")
            if status is None or status.get("state") != "up":
                continue

            ip = None
            mac = None
            hostname = None
            vendor = None

            for addr in host.findall("address"):
                addr_type = addr.get("addrtype")
                if addr_type == "ipv4":
                    ip = addr.get("addr")
                elif addr_type == "mac":
                    mac = addr.get("addr", "").lower().replace("-", ":")
                    vendor = addr.get("vendor")

            hostnames = host.find("hostnames")
            if hostnames is not None:
                name_elem = hostnames.find("hostname")
                if name_elem is not None:
                    hostname = name_elem.get("name")

            if ip:
                devices.append(
                    DiscoveredDevice(
                        ip=ip,
                        mac=mac,
                        hostname=hostname,
                        vendor=vendor,
                        is_pi=_is_pi_mac(mac),
                    )
                )
    except ET.ParseError as e:
        log.warning("Failed to parse nmap XML: %s", e)
    return devices


async def _check_agent_port(ip: str, port: int = 9101, timeout: float = 1.0) -> bool:
    """Check if the pimon agent port is open on a device."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port), timeout=timeout
        )
        writer.close()
        await writer.wait_closed()
        return True
    except (TimeoutError, OSError):
        return False


async def scan_network(
    subnet: str | None = None,
    check_agent_port: bool = True,
    pis_only: bool = False,
) -> list[DiscoveredDevice]:
    """Scan the network for devices, optionally filtering to Raspberry Pis.

    Args:
        subnet: CIDR notation subnet to scan (e.g. '192.168.1.0/24').
                If None, auto-detects local subnets.
        check_agent_port: If True, probe port 9101 on discovered Pis.
        pis_only: If True, only return devices identified as Raspberry Pis.

    Returns:
        List of discovered devices.

    Raises:
        RuntimeError: If nmap is not installed.
    """
    nmap_path = shutil.which("nmap")
    if not nmap_path:
        raise RuntimeError(
            "nmap is not installed. Install it with: sudo apt install nmap"
        )

    if subnet:
        subnets = [subnet]
    else:
        subnets, method = _get_local_subnets()
        log.info("Subnet detection method: %s", method)
    if not subnets:
        raise RuntimeError("Could not determine local subnet to scan")

    all_devices: list[DiscoveredDevice] = []

    for target in subnets:
        log.info("Scanning subnet %s", target)
        # -sn: ping scan (no port scan)
        # -oX -: output XML to stdout
        # --privileged or run as root to get MAC addresses
        cmd = [nmap_path, "-sn", "-oX", "-", target]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
        except TimeoutError:
            log.error("nmap scan timed out for %s", target)
            continue

        if proc.returncode != 0:
            log.warning("nmap returned %d: %s", proc.returncode, stderr.decode())

        devices = _parse_nmap_xml(stdout.decode())
        all_devices.extend(devices)

    # Filter to Pis only if requested
    if pis_only:
        all_devices = [d for d in all_devices if d.is_pi]

    # Check agent port on Pis
    if check_agent_port:
        pis = [d for d in all_devices if d.is_pi]
        if pis:
            results = await asyncio.gather(
                *[_check_agent_port(d.ip) for d in pis], return_exceptions=True
            )
            for device, port_open in zip(pis, results, strict=True):
                if isinstance(port_open, bool):
                    device.agent_port_open = port_open

    # Sort: Pis first, then by IP
    all_devices.sort(
        key=lambda d: (not d.is_pi, [int(p) for p in d.ip.split(".")])
    )

    return all_devices


def nmap_available() -> bool:
    """Check if nmap is installed and available."""
    return shutil.which("nmap") is not None
