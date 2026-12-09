"""Optional UPnP IGD / NAT-PMP port mapping for P2P peers.

This module is intentionally dependency-free and opt-in. It opens exactly one
TCP port for the local peer server, verifies that UPnP control URLs point at
private non-loopback/non-link-local addresses (blocking cloud metadata SSRF),
and removes the mapping on close. It is not a
replacement for WebRTC/STUN/TURN: routers that support neither protocol still
require manual port forwarding or the server fallback.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import struct
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

NATPMP_PORT = 5351
SSDP_ADDRESS = ("239.255.255.250", 1900)
MAX_DESCRIPTION_BYTES = 1 << 20


@dataclass(frozen=True, slots=True)
class NATMapping:
    method: str
    external_ip: str
    external_port: int
    local_ip: str
    local_port: int
    lease_seconds: int


@dataclass(frozen=True, slots=True)
class _UPnPDevice:
    control_url: str
    service_type: str
    location: str


def _local_ip(remote: str) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((remote, 9))
        return str(sock.getsockname()[0])
    finally:
        sock.close()


def _default_gateway() -> str | None:
    """Read the Linux IPv4 default gateway from /proc/net/route."""
    try:
        with open("/proc/net/route", encoding="ascii") as handle:
            next(handle)
            for line in handle:
                fields = line.split()
                if len(fields) < 3 or fields[1] != "00000000":
                    continue
                raw = int(fields[2], 16)
                return socket.inet_ntoa(struct.pack("<I", raw))
    except (OSError, ValueError, StopIteration):
        return None
    return None


def _is_public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return address.version == 4 and address.is_global


def _natpmp_external_ip(gateway: str, *, port: int, timeout: float) -> str | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(max(0.2, timeout / 3))
        sock.sendto(b"\x00\x00", (gateway, port))
        data, _ = sock.recvfrom(128)
    except OSError:
        return None
    finally:
        sock.close()
    if len(data) < 8:
        return None
    version, opcode, result, _epoch, raw_ip = struct.unpack("!BBHI4s", data[:12])
    if version != 0 or opcode != 128 or result != 0:
        return None
    ip = socket.inet_ntoa(raw_ip)
    return ip if _is_public_ip(ip) else None


def _natpmp_map(
    gateway: str, local_port: int, lease: int, *, port: int, timeout: float
) -> NATMapping | None:
    external_ip = _natpmp_external_ip(gateway, port=port, timeout=timeout)
    if external_ip is None:
        return None
    request = struct.pack("!BBHHHI", 0, 2, 0, local_port, local_port, max(60, lease))
    data = _natpmp_exchange(gateway, port, request, timeout)
    if data is None or len(data) < 16:
        return None
    version, opcode, result, _epoch, internal, external, lifetime = struct.unpack(
        "!BBHIHHI", data[:16]
    )
    if version != 0 or opcode != 130 or result != 0 or internal != local_port:
        return None
    if external == 0 or lifetime == 0:
        return None
    return NATMapping(
        method="natpmp",
        external_ip=external_ip,
        external_port=external,
        local_ip=_local_ip(gateway),
        local_port=local_port,
        lease_seconds=int(lifetime),
    )


def _natpmp_exchange(gateway: str, port: int, request: bytes, timeout: float) -> bytes | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(max(0.2, timeout / 3))
        for _ in range(3):
            try:
                sock.sendto(request, (gateway, port))
                data, _ = sock.recvfrom(128)
                return data
            except OSError:
                continue
    finally:
        sock.close()
    return None


def _natpmp_unmap(gateway: str, local_port: int, *, port: int, timeout: float) -> None:
    request = struct.pack("!BBHHHI", 0, 2, 0, local_port, local_port, 0)
    _ = _natpmp_exchange(gateway, port, request, timeout)


def _is_lan_host(host: str) -> bool:
    try:
        direct = ipaddress.ip_address(host)
        return direct.is_private and not direct.is_loopback and not direct.is_link_local
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not (address.is_private and not address.is_loopback and not address.is_link_local):
            return False
    return True


def _validate_control_url(url: str) -> tuple[str, int, str] | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (
        parsed.scheme != "http"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or not _is_lan_host(parsed.hostname)
    ):
        return None
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return parsed.hostname, port, path


def _http_get(url: str, timeout: float) -> bytes | None:
    target = _validate_control_url(url)
    if target is None:
        return None
    host, port, path = target
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        response = conn.getresponse()
        if response.status != 200:
            return None
        data = response.read(MAX_DESCRIPTION_BYTES + 1)
        return data if len(data) <= MAX_DESCRIPTION_BYTES else None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def _discover_upnp(timeout: float) -> _UPnPDevice | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.settimeout(0.5)
        sock.bind(("", 0))
        request = (
            "M-SEARCH * HTTP/1.1\r\n"
            "HOST: 239.255.255.250:1900\r\n"
            'MAN: "ssdp:discover"\r\n'
            "MX: 2\r\n"
            "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n"
        ).encode("ascii")
        sock.sendto(request, SSDP_ADDRESS)
        deadline = time.monotonic() + timeout
        locations: set[str] = set()
        while time.monotonic() < deadline:
            try:
                data, _ = sock.recvfrom(4096)
            except OSError:
                continue
            text = data.decode("iso-8859-1", "replace")
            for line in text.splitlines():
                if line.lower().startswith("location:"):
                    location = line.split(":", 1)[1].strip()
                    if _validate_control_url(location) is not None:
                        locations.add(location)
    finally:
        sock.close()
    for location in locations:
        xml_data = _http_get(location, timeout)
        if xml_data is None:
            continue
        device = _parse_device_xml(xml_data, location)
        if device is not None:
            return device
    return None


def _parse_device_xml(data: bytes, location: str) -> _UPnPDevice | None:
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return None
    for service in root.iter():
        if not service.tag.endswith("service"):
            continue
        values: dict[str, str] = {}
        for child in service:
            key = child.tag.rsplit("}", 1)[-1]
            values[key] = (child.text or "").strip()
        service_type = values.get("serviceType", "")
        control = values.get("controlURL", "")
        if not control or not (
            "WANIPConnection" in service_type or "WANPPPConnection" in service_type
        ):
            continue
        control_url = urljoin(location, control)
        if _validate_control_url(control_url) is None:
            continue
        return _UPnPDevice(control_url=control_url, service_type=service_type, location=location)
    return None


def _soap(device: _UPnPDevice, action: str, inner: str, timeout: float) -> str | None:
    target = _validate_control_url(device.control_url)
    if target is None:
        return None
    host, port, path = target
    body = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} xmlns:u="{device.service_type}">{inner}</u:{action}></s:Body>'
        "</s:Envelope>"
    ).encode()
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(
            "POST",
            path,
            body=body,
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPAction": f'"{device.service_type}#{action}"',
                "Connection": "close",
            },
        )
        response = conn.getresponse()
        data = response.read(MAX_DESCRIPTION_BYTES + 1)
        if response.status != 200 or len(data) > MAX_DESCRIPTION_BYTES:
            return None
        return data.decode("utf-8", "replace")
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def _xml_text(xml: str, tag: str) -> str | None:
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return None
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] == tag:
            return (node.text or "").strip()
    return None


def _upnp_map(
    device: _UPnPDevice, local_ip: str, local_port: int, lease: int, timeout: float
) -> NATMapping | None:
    external_xml = _soap(
        device, "GetExternalIPAddress", "<NewExternalIPAddress></NewExternalIPAddress>", timeout
    )
    if external_xml is None:
        return None
    external_ip = _xml_text(external_xml, "NewExternalIPAddress")
    if not external_ip or not _is_public_ip(external_ip):
        return None
    inner = (
        "<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{local_port}</NewExternalPort>"
        "<NewProtocol>TCP</NewProtocol>"
        f"<NewInternalPort>{local_port}</NewInternalPort>"
        f"<NewInternalClient>{local_ip}</NewInternalClient>"
        "<NewEnabled>1</NewEnabled>"
        "<NewPortMappingDescription>123png-p2p</NewPortMappingDescription>"
        f"<NewLeaseDuration>{max(60, lease)}</NewLeaseDuration>"
    )
    if _soap(device, "AddPortMapping", inner, timeout) is None:
        return None
    return NATMapping(
        method="upnp",
        external_ip=external_ip,
        external_port=local_port,
        local_ip=local_ip,
        local_port=local_port,
        lease_seconds=max(60, lease),
    )


def _upnp_unmap(device: _UPnPDevice, local_port: int, timeout: float) -> None:
    inner = (
        "<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{local_port}</NewExternalPort>"
        "<NewProtocol>TCP</NewProtocol>"
    )
    _ = _soap(device, "DeletePortMapping", inner, timeout)


class NATMapper:
    """Open and renew one TCP port mapping through NAT-PMP or UPnP IGD."""

    def __init__(
        self,
        local_port: int,
        *,
        lease_seconds: int = 3600,
        local_ip: str | None = None,
        gateway: str | None = None,
        natpmp_port: int = NATPMP_PORT,
        timeout: float = 2.0,
    ) -> None:
        if local_port < 1 or local_port > 65535:
            raise ValueError("local_port must be between 1 and 65535")
        if lease_seconds < 60:
            raise ValueError("lease_seconds must be at least 60")
        self.local_port = local_port
        self.lease_seconds = lease_seconds
        self.local_ip = local_ip
        self.gateway = gateway
        self.natpmp_port = natpmp_port
        self.timeout = timeout
        self.mapping: NATMapping | None = None
        self._kind: str | None = None
        self._device: _UPnPDevice | None = None

    def open(self) -> NATMapping | None:
        if self.mapping is not None:
            return self.mapping
        gateway = self.gateway or _default_gateway()
        if gateway:
            mapping = _natpmp_map(
                gateway,
                self.local_port,
                self.lease_seconds,
                port=self.natpmp_port,
                timeout=self.timeout,
            )
            if mapping is not None:
                self.mapping = mapping
                self._kind = "natpmp"
                self.gateway = gateway
                return mapping
        device = _discover_upnp(self.timeout)
        if device is not None:
            local_ip = self.local_ip or _local_ip(urlsplit(device.control_url).hostname or "")
            mapping = _upnp_map(device, local_ip, self.local_port, self.lease_seconds, self.timeout)
            if mapping is not None:
                self.mapping = mapping
                self._kind = "upnp"
                self._device = device
                return mapping
        return None

    def renew(self) -> bool:
        if self.mapping is None:
            return False
        if self._kind == "natpmp" and self.gateway:
            mapping = _natpmp_map(
                self.gateway,
                self.local_port,
                self.lease_seconds,
                port=self.natpmp_port,
                timeout=self.timeout,
            )
        elif self._kind == "upnp" and self._device is not None:
            mapping = _upnp_map(
                self._device,
                self.mapping.local_ip,
                self.local_port,
                self.lease_seconds,
                self.timeout,
            )
        else:
            return False
        if mapping is None:
            return False
        self.mapping = mapping
        return True

    def close(self) -> None:
        mapping = self.mapping
        if mapping is None:
            return
        if self._kind == "natpmp" and self.gateway:
            _natpmp_unmap(
                self.gateway, self.local_port, port=self.natpmp_port, timeout=self.timeout
            )
        elif self._kind == "upnp" and self._device is not None:
            _upnp_unmap(self._device, self.local_port, self.timeout)
        self.mapping = None
        self._kind = None
        self._device = None
