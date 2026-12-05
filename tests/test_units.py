"""systemd units: sandbox settings the helpers depend on."""

from __future__ import annotations

from pathlib import Path

UNITS = Path(__file__).resolve().parents[1] / "deploy" / "systemd"


def test_helper_can_list_interfaces() -> None:
    """unbound-checkconf resolves 'interface:' lines with getifaddrs(), which
    needs a netlink socket: on pi-dns1 every records save failed validation
    with 'getifaddrs: Address family not supported by protocol'."""
    unit = (UNITS / "pimon-helper@.service").read_text()
    families = next(
        line.split("=", 1)[1].split()
        for line in unit.splitlines()
        if line.startswith("RestrictAddressFamilies=")
    )
    assert "AF_NETLINK" in families
