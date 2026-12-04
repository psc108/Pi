from __future__ import annotations

import pytest
from pydantic import ValidationError

from pimon.hub.unbound import UnboundParseError, UnboundRecords, parse, render

SAMPLE = {
    "access_control": [
        {"netblock": "192.168.1.0/24", "action": "allow"},
        {"netblock": "0.0.0.0/0", "action": "refuse"},
    ],
    "local_zones": [{"name": "lan", "type": "static"}],
    "records": [
        {"name": "nas.lan", "type": "A", "value": "192.168.1.20", "ptr": True},
        {"name": "nas6.lan", "type": "AAAA", "value": "fd00::0020", "ttl": 60},
        {"name": "files.lan", "type": "CNAME", "value": "nas.lan"},
        {"name": "lan", "type": "MX", "value": "10 mail.lan"},
        {"name": "_dmarc.lan", "type": "TXT", "value": "v=DMARC1; p=none"},
        {"name": "_sip._tcp.lan", "type": "SRV", "value": "0 5 5060 pbx.lan"},
    ],
    "forward_zones": [
        {
            "name": ".",
            "addrs": ["1.1.1.1@853#cloudflare-dns.com", "9.9.9.9@853#dns.quad9.net"],
            "tls": True,
        },
        {"name": "corp.example", "addrs": ["10.0.0.53"]},
    ],
}


def test_roundtrip() -> None:
    model = UnboundRecords.model_validate(SAMPLE)
    text = render(model)
    assert parse(text) == model
    assert render(parse(text)) == text


def test_render_layout() -> None:
    text = render(UnboundRecords.model_validate(SAMPLE))
    assert text.startswith("# Managed by pimon")
    assert '    local-data: "nas.lan. 3600 IN A 192.168.1.20"' in text
    assert '    local-data-ptr: "192.168.1.20 nas.lan."' in text
    assert "    local-data: '_dmarc.lan. 3600 IN TXT \"v=DMARC1; p=none\"'" in text
    assert '    local-data: "nas6.lan. 60 IN AAAA fd00::20"' in text  # normalised
    assert "    forward-addr: 1.1.1.1@853#cloudflare-dns.com" in text
    assert "    forward-tls-upstream: yes" in text
    assert "    access-control: 192.168.1.0/24 allow" in text


def test_empty() -> None:
    assert render(UnboundRecords()).count("\n") == 3  # header only
    assert parse("") == UnboundRecords()
    assert parse(render(UnboundRecords())) == UnboundRecords()


@pytest.mark.parametrize(
    "record",
    [
        {"name": "x.lan", "type": "A", "value": "1.2.3.4\nserver:"},
        {"name": "x.lan", "type": "A", "value": '1.2.3.4" include: "/etc/shadow'},
        {"name": 'x.lan" A 1.1.1.1', "type": "A", "value": "1.2.3.4"},
        {"name": "x.lan", "type": "TXT", "value": 'say "hi"'},
        {"name": "x.lan", "type": "TXT", "value": "line\nbreak"},
        {"name": "x.lan", "type": "TXT", "value": "back\\slash"},
        {"name": "x.lan", "type": "A", "value": "999.1.1.1"},
        {"name": "x.lan", "type": "CNAME", "value": "bad name.lan"},
        {"name": "x.lan", "type": "MX", "value": "mail.lan"},
        {"name": "x.lan", "type": "CNAME", "value": "y.lan", "ptr": True},
        {"name": "-bad.lan", "type": "A", "value": "1.2.3.4"},
        {"name": ".", "type": "A", "value": "1.2.3.4"},
        {"name": "x.lan", "type": "A", "value": "1.2.3.4", "ttl": -1},
    ],
)
def test_rejects_unsafe_or_invalid_records(record: dict) -> None:
    with pytest.raises(ValidationError):
        UnboundRecords.model_validate({"records": [record]})


@pytest.mark.parametrize(
    "zone",
    [
        {"name": ".", "addrs": ["1.1.1.1 forward-addr: 6.6.6.6"]},
        {"name": ".", "addrs": ["1.1.1.1@99999"]},
        {"name": ".", "addrs": ["dns.google"]},
        {"name": ".", "addrs": []},
    ],
)
def test_rejects_bad_forward_zones(zone: dict) -> None:
    with pytest.raises(ValidationError):
        UnboundRecords.model_validate({"forward_zones": [zone]})


def test_rejects_duplicate_forward_zones() -> None:
    fz = {"name": ".", "addrs": ["1.1.1.1"]}
    with pytest.raises(ValidationError):
        UnboundRecords.model_validate({"forward_zones": [fz, fz]})


@pytest.mark.parametrize(
    "text",
    [
        'server:\n    include: "/etc/shadow"\n',
        "server:\n    verbosity: 5\n",
        'local-data: "a.lan. 60 IN A 1.2.3.4"\n',  # outside a block
        'server:\n    local-data-ptr: "1.2.3.4 a.lan."\n',  # orphan PTR
        "remote-control:\n    control-enable: yes\n",
        'forward-zone:\n    name: "."\n    forward-first: yes\n',
        'server:\n    local-data: "a.lan. 60 IN A 300.2.3.4"\n',
    ],
)
def test_parse_rejects_hand_edits(text: str) -> None:
    with pytest.raises(UnboundParseError):
        parse(text)
