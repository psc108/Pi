"""Tests for the network scanner module."""

import pytest

from pimon.hub.scanner import (
    PI_OUI_PREFIXES,
    DiscoveredDevice,
    _is_pi_mac,
    _parse_nmap_xml,
    nmap_available,
)


def test_pi_oui_prefixes():
    """Check that known Pi OUI prefixes are in the set."""
    assert "b8:27:eb" in PI_OUI_PREFIXES  # Original Pi Foundation
    assert "dc:a6:32" in PI_OUI_PREFIXES  # Pi 4 etc.
    assert "e4:5f:01" in PI_OUI_PREFIXES  # Newer devices


def test_is_pi_mac():
    """Test MAC address detection for Raspberry Pis."""
    assert _is_pi_mac("b8:27:eb:12:34:56") is True
    assert _is_pi_mac("B8:27:EB:12:34:56") is True  # Case insensitive
    assert _is_pi_mac("dc:a6:32:ab:cd:ef") is True
    assert _is_pi_mac("00:11:22:33:44:55") is False
    assert _is_pi_mac(None) is False
    assert _is_pi_mac("") is False


def test_parse_nmap_xml():
    """Test parsing of nmap XML output."""
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <nmaprun>
        <host>
            <status state="up"/>
            <address addr="192.168.1.100" addrtype="ipv4"/>
            <address addr="b8:27:eb:12:34:56" addrtype="mac" vendor="Raspberry Pi Foundation"/>
            <hostnames><hostname name="raspberrypi.local"/></hostnames>
        </host>
        <host>
            <status state="up"/>
            <address addr="192.168.1.101" addrtype="ipv4"/>
            <address addr="00:11:22:33:44:55" addrtype="mac" vendor="Generic"/>
        </host>
        <host>
            <status state="down"/>
            <address addr="192.168.1.102" addrtype="ipv4"/>
        </host>
    </nmaprun>"""
    devices = _parse_nmap_xml(xml)
    assert len(devices) == 2  # Down host not included

    pi = devices[0]
    assert pi.ip == "192.168.1.100"
    assert pi.mac == "b8:27:eb:12:34:56"
    assert pi.hostname == "raspberrypi.local"
    assert pi.vendor == "Raspberry Pi Foundation"
    assert pi.is_pi is True

    other = devices[1]
    assert other.ip == "192.168.1.101"
    assert other.is_pi is False


def test_discovered_device_to_dict():
    """Test DiscoveredDevice serialization."""
    device = DiscoveredDevice(
        ip="192.168.1.100",
        mac="b8:27:eb:12:34:56",
        hostname="raspberrypi",
        vendor="Raspberry Pi Foundation",
        is_pi=True,
        agent_port_open=True,
    )
    d = device.to_dict()
    assert d["ip"] == "192.168.1.100"
    assert d["mac"] == "b8:27:eb:12:34:56"
    assert d["hostname"] == "raspberrypi"
    assert d["is_pi"] is True
    assert d["agent_port_open"] is True


def test_nmap_available():
    """Check that nmap_available returns a boolean."""
    result = nmap_available()
    assert isinstance(result, bool)
