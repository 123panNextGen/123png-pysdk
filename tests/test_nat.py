from __future__ import annotations

import socket
import struct
import threading
from pathlib import Path

import pytest

from png123 import Client
from png123.nat import (
    _natpmp_map,
    _natpmp_unmap,
    _parse_device_xml,
    _validate_control_url,
)
from png123.p2p import PeerNode


def test_natpmp_mapping_with_fake_gateway() -> None:
    received: list[bytes] = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    def serve() -> None:
        for _ in range(3):
            data, addr = sock.recvfrom(128)
            received.append(data)
            if data == b"\x00\x00":
                response = struct.pack("!BBHI4s", 0, 128, 0, 0, socket.inet_aton("8.8.8.8"))
            else:
                _version, _opcode, _reserved, internal, external, lifetime = struct.unpack(
                    "!BBHHHI", data
                )
                response = struct.pack("!BBHIHHI", 0, 130, 0, 0, internal, external, lifetime)
            sock.sendto(response, addr)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        mapping = _natpmp_map("127.0.0.1", 45678, 600, port=port, timeout=1.0)
        assert mapping is not None
        assert mapping.external_ip == "8.8.8.8"
        assert mapping.external_port == 45678
        assert mapping.local_ip == "127.0.0.1"
        _natpmp_unmap("127.0.0.1", 45678, port=port, timeout=1.0)
    finally:
        sock.close()
        thread.join(timeout=2)
    assert len(received) >= 3


def test_upnp_device_xml_and_control_url_policy() -> None:
    xml = b"""<?xml version="1.0"?>
    <root><device><serviceList><service>
      <serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType>
      <controlURL>/ctl/IPConn</controlURL>
    </service></serviceList></device></root>"""
    device = _parse_device_xml(xml, "http://192.168.1.1:5000/rootDesc.xml")
    assert device is not None
    assert device.control_url == "http://192.168.1.1:5000/ctl/IPConn"
    assert _validate_control_url("http://192.168.1.1:5000/ctl") is not None
    assert _validate_control_url("http://8.8.8.8/ctl") is None
    assert _validate_control_url("https://192.168.1.1/ctl") is None
    assert _validate_control_url("http://user:pass@192.168.1.1/ctl") is None


def test_nat_requires_non_loopback_listen(tmp_path: Path) -> None:
    node = PeerNode(
        "https://api.test",
        "pnk_test",
        cache_dir=tmp_path / "cache",
        listen_host="127.0.0.1",
        enable_nat=True,
        client=Client("https://api.test", trust_env=False),
    )
    with pytest.raises(ValueError):
        _ = node.start()
    node.stop()
