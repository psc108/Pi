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


def test_wifi_reconciler_is_installed_and_runnable() -> None:
    """pimon-wifi.service rebuilds virtual interfaces at boot and on replug:
    install.sh must ship it with its timer and udev rule, and the module it
    runs must exist."""
    import importlib

    unit = (UNITS / "pimon-wifi.service").read_text()
    assert "-m pimon.helper.wifi reconcile" in unit
    assert importlib.import_module("pimon.helper.wifi").main
    install = (UNITS.parent / "install.sh").read_text()
    for name in ("pimon-wifi.service", "pimon-wifi.timer", "90-pimon-wifi.rules"):
        assert name in install
    rule = (UNITS.parent / "udev" / "90-pimon-wifi.rules").read_text()
    assert 'SUBSYSTEM=="ieee80211"' in rule and "pimon-wifi.service" in rule


def test_install_offers_kismet() -> None:
    """--with-kismet adds the Kismet apt repo and implies --enable-control."""
    install = (UNITS.parent / "install.sh").read_text()
    assert "--with-kismet" in install and "kismetwireless.net/repos" in install
    assert "WITH_KISMET" in install
    # It must turn on service control (Kismet is driven through the helper).
    block = install.split("WITH_KISMET", 1)[1]
    assert "ENABLE_CONTROL=1" in block
