"""Peer-to-peer cache node and P2P-assisted downloads.

The server never carries file bytes for P2P transfers. It issues a signed,
short-lived ticket per peer and returns the per-chunk SHA-256 manifest over the
authenticated API connection. Peers return AES-GCM encrypted chunks using a key
wrapped to their X25519 public key; the downloading client decrypts and verifies
each chunk before writing it.

P2P support needs the optional dependency::

    pip install "123png-pysdk[p2p]"
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import ipaddress
import json
import os
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ._common import ProgressCallback
from .errors import APIError, P2PError, P2PIntegrityError, P2PTicketError, raise_for_response
from .models import P2PDownloadResult, P2PManifest, P2PPeerRegistration
from .nat import NATMapper

if TYPE_CHECKING:
    from .client import Client

TICKET_PAYLOAD_LEN = 157
TICKET_LEN = 221
CONTENT_KEY_LEN = 32
TICKET_KDF_INFO = b"123png-p2p-ticket-v1"
CACHE_BLOB_RE = frozenset("0123456789abcdef")


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(value: str) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_hash(value: str) -> bool:
    return len(value) == 64 and all(c in CACHE_BLOB_RE for c in value.lower())


@dataclass(frozen=True, slots=True)
class _Ticket:
    peer_id: UUID
    file_hash: str
    chunk_size: int
    chunk_count: int
    expires_at: int
    ephemeral_public: bytes
    nonce: bytes
    wrapped_key: bytes


def parse_ticket(ticket: str, server_public_key: str, *, now: float | None = None) -> _Ticket:
    """Verify and parse a server ticket. Raises ValueError when invalid."""
    try:
        raw = _b64d(ticket)
    except (ValueError, binascii.Error) as exc:  # type: ignore[attr-defined]
        raise ValueError("invalid ticket encoding") from exc
    if len(raw) != TICKET_LEN or raw[0] != 1:
        raise ValueError("unsupported ticket format")
    try:
        public = Ed25519PublicKey.from_public_bytes(_b64d(server_public_key))
        public.verify(raw[TICKET_PAYLOAD_LEN:], raw[:TICKET_PAYLOAD_LEN])
    except (InvalidSignature, ValueError) as exc:
        raise ValueError("invalid ticket signature") from exc
    expires = struct.unpack(">q", raw[57:65])[0]
    current = time.time() if now is None else now
    if current >= expires:
        raise ValueError("ticket expired")
    file_hash = raw[17:49].hex()
    chunk_size, chunk_count = struct.unpack(">II", raw[49:57])
    if chunk_size <= 0 or chunk_count <= 0:
        raise ValueError("invalid ticket bounds")
    return _Ticket(
        peer_id=UUID(bytes=raw[1:17]),
        file_hash=file_hash,
        chunk_size=chunk_size,
        chunk_count=chunk_count,
        expires_at=expires,
        ephemeral_public=raw[65:97],
        nonce=raw[97:109],
        wrapped_key=raw[109:157],
    )


def _unwrap_content_key(ticket: _Ticket, private_key: X25519PrivateKey) -> bytes:
    ephemeral = X25519PublicKey.from_public_bytes(ticket.ephemeral_public)
    shared = private_key.exchange(ephemeral)
    wrapping = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=TICKET_KDF_INFO).derive(
        shared
    )
    key = AESGCM(wrapping).decrypt(ticket.nonce, ticket.wrapped_key, None)
    if len(key) != CONTENT_KEY_LEN:
        raise ValueError("invalid content key")
    return key


class _PeerHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], node: PeerNode) -> None:
        self.node = node
        self.requests = threading.BoundedSemaphore(64)
        super().__init__(address, _PeerHandler)


class _PeerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "123png-peer/1"

    @property
    def node(self) -> PeerNode:
        return cast(_PeerHTTPServer, self.server).node

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15.0)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if not self.node._requests.acquire(blocking=False):
            self._send_error(503, "busy")
            return
        try:
            path = urlsplit(self.path).path
            base = self.node.base_path
            if base != "/" and not path.startswith(base + "/"):
                self._send_error(404, "not found")
                return
            rel = path[len(base) :] if base != "/" else path
            if rel == "/p2p/v1/health":
                self._send_json({"status": "ok", "peer_id": str(self.node.peer_id or "")})
                return
            parts = rel.split("/")
            if len(parts) == 6 and parts[:4] == ["", "p2p", "v1", "chunks"]:
                self._serve_chunk(parts[4], parts[5])
                return
            self._send_error(404, "not found")
        finally:
            self.node._requests.release()

    def _serve_chunk(self, raw_hash: str, raw_index: str) -> None:
        if not _valid_hash(raw_hash) or not raw_index.isdigit():
            self._send_error(400, "invalid chunk path")
            return
        index = int(raw_index)
        ticket_raw = self.headers.get("Authorization", "")
        if not ticket_raw.startswith("Bearer "):
            self._send_error(401, "missing ticket")
            return
        try:
            ticket = parse_ticket(ticket_raw[7:], self.node.server_public_key or "")
        except ValueError as exc:
            self._send_error(401, str(exc))
            return
        if ticket.peer_id != self.node.peer_id or ticket.file_hash != raw_hash.lower():
            self._send_error(403, "ticket does not match peer or content")
            return
        if index >= ticket.chunk_count:
            self._send_error(404, "chunk index out of range")
            return
        blob_path = self.node._blob_dir / raw_hash.lower()
        try:
            fd = os.open(blob_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            self._send_error(404, "content not cached")
            return
        try:
            size = os.fstat(fd).st_size
            expected_count = (size + ticket.chunk_size - 1) // ticket.chunk_size
            if expected_count != ticket.chunk_count:
                self._send_error(409, "cached content does not match ticket")
                return
            offset = index * ticket.chunk_size
            length = min(ticket.chunk_size, size - offset)
            if length <= 0:
                self._send_error(404, "chunk index out of range")
                return
            data = os.pread(fd, length, offset)
        finally:
            os.close(fd)
        if len(data) != length:
            self._send_error(500, "short read")
            return
        with contextlib.suppress(OSError):
            os.utime(blob_path, None)
        digest = hashlib.sha256(data).hexdigest()
        expected = self.headers.get("X-123png-Chunk-SHA256", "").lower()
        if expected and digest != expected:
            self._send_error(409, "cached chunk checksum mismatch")
            return
        try:
            key = _unwrap_content_key(ticket, self.node._private_key)
        except (ValueError, InvalidSignature, InvalidTag):
            self._send_error(401, "invalid ticket key")
            return
        nonce = os.urandom(12)
        body = nonce + AESGCM(key).encrypt(nonce, data, None)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-123png-Chunk-SHA256", digest)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status: int, message: str) -> None:
        self._send_json({"error": {"code": "p2p_error", "message": message}}, status)


class PeerNode:
    """A cache node that serves verified chunks to other clients.

    The cache directory contains plaintext blobs with mode 0600. It is created
    with 0700 permissions; use full-disk encryption if local at-rest secrecy is
    required.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        cache_dir: str | Path,
        name: str = "peer",
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
        public_endpoint: str | None = None,
        heartbeat_interval: float = 60.0,
        max_cache_bytes: int | None = None,
        enable_nat: bool = False,
        nat_lease_seconds: int = 3600,
        client: Client | None = None,
    ) -> None:
        from .client import Client

        self.cache_dir = Path(cache_dir).expanduser().resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.cache_dir, 0o700)
        self._blob_dir = self.cache_dir / "blobs"
        self._blob_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self._blob_dir, 0o700)
        self.name = name
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.public_endpoint = public_endpoint.rstrip("/") if public_endpoint else None
        self.heartbeat_interval = max(5.0, heartbeat_interval)
        if max_cache_bytes is not None and max_cache_bytes < 0:
            raise ValueError("max_cache_bytes must not be negative")
        self.max_cache_bytes = max_cache_bytes or None
        self.enable_nat = enable_nat
        self.nat_lease_seconds = max(60, nat_lease_seconds)
        self._nat_mapper: NATMapper | None = None
        self._client = client or Client(base_url, token=token)
        self._owns_client = client is None
        self._private_key = self._load_or_create_key()
        self._requests = threading.BoundedSemaphore(64)
        self._cache_lock = threading.Lock()
        self._cached: set[str] = set()
        self._server: _PeerHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.peer_id: UUID | None = None
        self.server_public_key: str | None = None
        self.server_key_id: str | None = None
        self.endpoint: str | None = None
        self.expires_at: float | None = None
        self.base_path = "/"
        self._scan_cache()
        self._evict_cache()

    @property
    def public_key(self) -> str:
        return _b64e(
            self._private_key.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
        )

    @property
    def cached_hashes(self) -> list[str]:
        with self._cache_lock:
            return sorted(self._cached)

    @property
    def nat_mapping(self) -> Any | None:
        return self._nat_mapper.mapping if self._nat_mapper is not None else None

    @property
    def cached_bytes(self) -> int:
        total = 0
        with self._cache_lock:
            for digest in self._cached:
                try:
                    total += (self._blob_dir / digest).stat().st_size
                except OSError:
                    continue
        return total

    def _evict_cache(self, *, keep: str | None = None) -> None:
        """Remove least-recently-used blobs until the cache fits the limit."""
        if self.max_cache_bytes is None:
            return
        with self._cache_lock:
            entries: list[tuple[float, int, str]] = []
            total = 0
            for digest in list(self._cached):
                path = self._blob_dir / digest
                try:
                    stat = path.stat()
                except OSError:
                    self._cached.discard(digest)
                    continue
                entries.append((stat.st_mtime, stat.st_size, digest))
                total += stat.st_size
            if total <= self.max_cache_bytes:
                return
            entries.sort()
            for _mtime, size, digest in entries:
                if total <= self.max_cache_bytes:
                    break
                if digest == keep:
                    continue
                try:
                    (self._blob_dir / digest).unlink()
                except OSError:
                    continue
                self._cached.discard(digest)
                total -= size

    def _load_or_create_key(self) -> X25519PrivateKey:
        path = self.cache_dir / "peer_key.pem"
        if path.exists():
            os.chmod(path, 0o600)
            raw = path.read_bytes()
            key = serialization.load_pem_private_key(raw, password=None)
            if not isinstance(key, X25519PrivateKey):
                raise ValueError("peer key file is not an X25519 key")
            return key
        key = X25519PrivateKey.generate()
        raw = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        return key

    def _scan_cache(self) -> None:
        for entry in self._blob_dir.iterdir():
            if entry.is_file() and _valid_hash(entry.name):
                os.chmod(entry, 0o600)
                with self._cache_lock:
                    self._cached.add(entry.name)

    def start(self) -> PeerNode:
        """Start the peer HTTP server, register with the server and heartbeat."""
        if self._server is not None:
            return self
        if (
            self.enable_nat
            and not self.public_endpoint
            and self.listen_host in {"127.0.0.1", "::1", "localhost"}
        ):
            raise ValueError("enable_nat requires a non-loopback listen_host")
        server = _PeerHTTPServer((self.listen_host, self.listen_port), self)
        self._server = server
        port = int(server.server_address[1])
        if self.public_endpoint:
            endpoint = self.public_endpoint
        elif self.enable_nat:
            local_ip = None if self.listen_host in {"0.0.0.0", "::", ""} else self.listen_host
            mapper = NATMapper(port, lease_seconds=self.nat_lease_seconds, local_ip=local_ip)
            mapping = mapper.open()
            if mapping is None:
                server.server_close()
                raise RuntimeError(
                    "NAT port mapping failed; configure public_endpoint or port forwarding"
                )
            self._nat_mapper = mapper
            endpoint = f"http://{mapping.external_ip}:{mapping.external_port}"
        else:
            host = self.listen_host
            if host in {"0.0.0.0", "::", ""}:
                host = "127.0.0.1"
            endpoint = f"http://{host}:{port}"
        self.endpoint = endpoint
        self.base_path = urlsplit(endpoint).path.rstrip("/") or "/"
        if self.base_path != "/" and not self.base_path.startswith("/"):
            server.server_close()
            raise ValueError("public_endpoint path must be absolute")
        self._thread = threading.Thread(
            target=server.serve_forever, name="png123-peer", daemon=True
        )
        self._thread.start()
        try:
            self._register()
        except Exception:
            if self._nat_mapper is not None:
                self._nat_mapper.close()
                self._nat_mapper = None
            server.shutdown()
            server.server_close()
            self._server = None
            raise
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, name="png123-peer-heartbeat", daemon=True
        )
        self._heartbeat_thread.start()
        return self

    def _register(self) -> None:
        reg = self._client.register_peer(
            self.name, self.endpoint or "", self.public_key, self.cached_hashes
        )
        self._apply_registration(reg)

    def _apply_registration(self, reg: P2PPeerRegistration) -> None:
        self.peer_id = reg.peer.id
        self.server_public_key = reg.server_public_key
        self.server_key_id = reg.server_key_id
        self.endpoint = reg.peer.endpoint
        self.expires_at = reg.peer.expires_at.timestamp() if reg.peer.expires_at else None
        self.base_path = urlsplit(self.endpoint).path.rstrip("/") or "/"

    def _heartbeat_loop(self) -> None:
        while True:
            interval = self.heartbeat_interval
            if self.expires_at is not None:
                remaining = self.expires_at - time.time()
                interval = min(interval, max(5.0, remaining / 3))
            if self._stop.wait(interval):
                return
            try:
                self._advertise()
            except Exception:
                self._stop.wait(min(30.0, interval))

    def _advertise(self) -> None:
        if self.peer_id is None or self.endpoint is None:
            return
        if self._nat_mapper is not None:
            if not self._nat_mapper.renew():
                self._nat_mapper.close()
                if self._nat_mapper.open() is None:
                    raise RuntimeError("NAT mapping renewal failed")
            mapping = self._nat_mapper.mapping
            if mapping is not None:
                self.endpoint = f"http://{mapping.external_ip}:{mapping.external_port}"
        try:
            reg = self._client.update_peer(
                self.peer_id, self.name, self.endpoint, self.public_key, self.cached_hashes
            )
            self._apply_registration(reg)
        except APIError as exc:
            if exc.status_code == 404:
                self._register()
            else:
                raise

    def stop(self) -> None:
        """Stop heartbeat/server and best-effort deregister the peer."""
        self._stop.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=2)
        if self.peer_id is not None:
            with contextlib.suppress(Exception):
                self._client.delete_peer(self.peer_id)
        if self._nat_mapper is not None:
            self._nat_mapper.close()
            self._nat_mapper = None
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._owns_client:
            self._client.close()
        self._server = None
        self._thread = None

    def __enter__(self) -> PeerNode:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()

    def cache_file(self, path: str | Path, *, content_hash: str | None = None) -> str:
        """Copy a file into the cache and advertise it to the server."""
        source = Path(path)
        digest = content_hash.lower() if content_hash else _sha256_file(source)
        if not _valid_hash(digest):
            raise ValueError("content_hash must be a SHA-256 hex digest")
        size = source.stat().st_size
        if self.max_cache_bytes is not None and size > self.max_cache_bytes:
            raise ValueError("file exceeds max_cache_bytes")
        if content_hash and _sha256_file(source) != digest:
            raise ValueError("content hash does not match file")
        destination = self._blob_dir / digest
        if (
            destination.exists()
            and destination.stat().st_size == size
            and _sha256_file(destination) == digest
        ):
            os.chmod(destination, 0o600)
            os.utime(destination, None)
            with self._cache_lock:
                self._cached.add(digest)
        else:
            tmp = destination.with_suffix(f".tmp-{os.getpid()}-{threading.get_ident()}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with source.open("rb") as src, os.fdopen(fd, "wb", closefd=False) as dst:
                    while chunk := src.read(1 << 20):
                        _ = dst.write(chunk)
                    dst.flush()
                    os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, destination)
            with self._cache_lock:
                self._cached.add(digest)
        self._evict_cache(keep=digest)
        if self.peer_id is not None:
            with contextlib.suppress(Exception):
                self._advertise()
        return digest


# --- download engine -------------------------------------------------------


def _validate_manifest(manifest: P2PManifest) -> None:
    if manifest.size <= 0 or manifest.chunk_size <= 0 or manifest.chunk_count <= 0:
        raise P2PIntegrityError("invalid P2P manifest bounds")
    if (manifest.size + manifest.chunk_size - 1) // manifest.chunk_size != manifest.chunk_count:
        raise P2PIntegrityError("P2P chunk count does not match size")
    if len(manifest.chunk_hashes) != manifest.chunk_count:
        raise P2PIntegrityError("P2P manifest has the wrong number of chunk hashes")
    if not _valid_hash(manifest.hash):
        raise P2PIntegrityError("invalid P2P file hash")
    if any(not _valid_hash(h) for h in manifest.chunk_hashes):
        raise P2PIntegrityError("invalid P2P chunk hash")


def _peer_allowed(endpoint: str, allow_private: bool) -> bool:
    try:
        parsed = urlsplit(endpoint)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        return False
    if parsed.password is not None:
        return False
    if allow_private:
        return True
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        infos = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not address.is_global:
            return False
    return True


def _chunk_url(endpoint: str, file_hash: str, index: int) -> str:
    return f"{endpoint.rstrip('/')}/p2p/v1/chunks/{file_hash}/{index}"


def _fetch_peer_chunk(
    client: Client,
    route: Any,
    file_hash: str,
    index: int,
    expected_hash: bytes,
    chunk_size: int,
) -> bytes:
    key = _b64d(route.key) if route.key else b""
    if len(key) != CONTENT_KEY_LEN:
        raise P2PIntegrityError("invalid peer content key")
    headers = {
        "Authorization": f"Bearer {route.ticket}",
        "X-123png-Chunk-SHA256": expected_hash.hex(),
        "Accept": "application/octet-stream",
    }
    limit = chunk_size + 12 + 16
    with (
        httpx.Client(
            timeout=httpx.Timeout(30.0, connect=5.0, read=20.0),
            follow_redirects=False,
            trust_env=client.trust_env,
        ) as http,
        http.stream(
            "GET", _chunk_url(route.endpoint, file_hash, index), headers=headers
        ) as response,
    ):
        if response.status_code == 401 or response.status_code == 403:
            raise P2PTicketError(response.status_code)
        if not response.is_success:
            _ = response.read()
            raise_for_response(response)
        body = bytearray()
        for part in response.iter_bytes():
            if len(body) + len(part) > limit:
                raise P2PIntegrityError("peer response is too large")
            body.extend(part)
    if len(body) < 12 + 16:
        raise P2PIntegrityError("peer response has an invalid length")
    nonce, ciphertext = bytes(body[:12]), bytes(body[12:])
    try:
        data = AESGCM(key).decrypt(nonce, ciphertext, None)
    except Exception as exc:
        raise P2PIntegrityError("peer response failed authentication") from exc
    if hashlib.sha256(data).digest() != expected_hash:
        raise P2PIntegrityError("peer chunk checksum mismatch")
    return data


def _fetch_server_chunk(
    client: Client,
    file_id: str | None,
    share_token: str | None,
    start: int,
    length: int,
    *,
    share_password: str | None = None,
) -> bytes:
    headers = {"Range": f"bytes={start}-{start + length - 1}"}
    if share_token is not None:
        path = f"api/v1/shares/{quote(share_token, safe='')}/content"
        if share_password is not None:
            headers["X-Share-Password"] = share_password
    else:
        path = f"api/v1/files/{file_id}/content"
    response = client._request("GET", path, headers=headers)
    data = response.content
    if len(data) != length:
        if response.status_code == 200 and len(data) >= start + length:
            data = data[start : start + length]
        else:
            raise P2PError("server fallback returned an unexpected length")
    return data


def _download_share_whole(
    client: Client, token: str, target: Path, size: int, *, password: str | None = None
) -> P2PDownloadResult:
    """Fallback a share in one request so the download counter advances once."""
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = client.download_share_to(token, target, password=password)
    actual = target.stat().st_size
    if actual != size:
        raise P2PError("share fallback returned an unexpected size")
    return P2PDownloadResult(
        destination=str(target),
        size=actual,
        bytes_from_peers=0,
        bytes_from_server=actual,
        chunks_from_peers=0,
        chunks_from_server=0,
        peers_used=0,
    )


def _state_path(destination: Path) -> Path:
    return destination.with_name(destination.name + ".p2p.json")


def _temp_path(destination: Path) -> Path:
    return destination.with_name(destination.name + ".p2p-part")


def _load_state(path: Path, manifest: P2PManifest) -> set[int]:
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return set()
    if (
        raw.get("etag") != manifest.manifest_etag
        or raw.get("size") != manifest.size
        or raw.get("chunk_size") != manifest.chunk_size
        or raw.get("chunk_count") != manifest.chunk_count
    ):
        return set()
    try:
        bits = _b64d(str(raw.get("completed", "")))
    except (ValueError, binascii.Error):  # type: ignore[attr-defined]
        return set()
    if len(bits) != (manifest.chunk_count + 7) // 8:
        return set()
    return {i for i in range(manifest.chunk_count) if bits[i // 8] & (1 << (i % 8))}


def _save_state(path: Path, manifest: P2PManifest, completed: set[int]) -> None:
    bits = bytearray((manifest.chunk_count + 7) // 8)
    for index in completed:
        bits[index // 8] |= 1 << (index % 8)
    body = json.dumps(
        {
            "etag": manifest.manifest_etag,
            "size": manifest.size,
            "chunk_size": manifest.chunk_size,
            "chunk_count": manifest.chunk_count,
            "completed": _b64e(bytes(bits)),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.write(fd, body)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def download_p2p(
    client: Client,
    file_id: str | UUID | None,
    destination: str | Path,
    *,
    share_token: str | None,
    share_password: str | None,
    allow_private_peers: bool,
    max_parallel: int,
    chunk_retries: int,
    fallback: bool,
    progress: ProgressCallback | None,
    peer: Any | None,
) -> P2PDownloadResult:
    """Fetch a manifest and run the P2P download engine."""
    if file_id is None and share_token is None:
        raise ValueError("file_id or share_token is required")
    try:
        manifest = (
            client.get_share_p2p_manifest(share_token, password=share_password)
            if share_token is not None
            else client.get_p2p_manifest(cast(str | UUID, file_id))
        )
    except APIError as exc:
        if fallback and exc.code == "p2p_disabled":
            target = Path(destination).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            if share_token is not None:
                _ = client.download_share_to(share_token, target, password=share_password)
            else:
                _ = client.download_file_to(cast(str | UUID, file_id), target)
            size = target.stat().st_size
            return P2PDownloadResult(
                destination=str(target),
                size=size,
                bytes_from_peers=0,
                bytes_from_server=size,
                chunks_from_peers=0,
                chunks_from_server=0,
                peers_used=0,
            )
        raise
    return download_p2p_manifest(
        client,
        file_id,
        destination,
        share_token=share_token,
        share_password=share_password,
        manifest=manifest,
        allow_private_peers=allow_private_peers,
        max_parallel=max_parallel,
        chunk_retries=chunk_retries,
        fallback=fallback,
        progress=progress,
        peer=peer,
    )


def download_p2p_manifest(
    client: Client,
    file_id: str | UUID | None,
    destination: str | Path,
    *,
    share_token: str | None,
    share_password: str | None,
    manifest: P2PManifest,
    allow_private_peers: bool,
    max_parallel: int,
    chunk_retries: int,
    fallback: bool,
    progress: ProgressCallback | None,
    peer: Any | None,
) -> P2PDownloadResult:
    """Download using an already-fetched manifest (used by AsyncClient)."""
    if file_id is None and share_token is None:
        raise ValueError("file_id or share_token is required")
    _validate_manifest(manifest)
    target = Path(destination).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    if (
        target.exists()
        and target.stat().st_size == manifest.size
        and _sha256_file(target) == manifest.hash
    ):
        return P2PDownloadResult(
            destination=str(target),
            size=manifest.size,
            bytes_from_peers=0,
            bytes_from_server=0,
            chunks_from_peers=0,
            chunks_from_server=0,
            peers_used=0,
        )
    routes = [
        route
        for route in manifest.peers
        if _peer_allowed(route.endpoint, allow_private_peers)
        and (route.expires_at is None or route.expires_at.timestamp() > time.time())
    ]
    routes_lock = threading.Lock()
    last_refresh = 0.0

    def refresh_routes() -> bool:
        nonlocal routes, last_refresh
        if share_token is not None or file_id is None:
            return False
        now = time.time()
        with routes_lock:
            if now - last_refresh < 5.0:
                return False
            try:
                fresh = client.get_p2p_manifest(file_id)
            except (APIError, httpx.HTTPError):
                return False
            if fresh.hash != manifest.hash or fresh.manifest_etag != manifest.manifest_etag:
                return False
            candidates = [
                route
                for route in fresh.peers
                if _peer_allowed(route.endpoint, allow_private_peers)
                and (route.expires_at is None or route.expires_at.timestamp() > now)
            ]
            if candidates:
                routes = candidates
            last_refresh = now
            return bool(candidates)

    if not routes and not fallback:
        raise P2PError("no reachable P2P peers and fallback is disabled")
    if share_token is not None and not routes:
        return _download_share_whole(
            client, share_token, target, manifest.size, password=share_password
        )
    if routes:
        nearest = min(
            (route.expires_at.timestamp() for route in routes if route.expires_at is not None),
            default=float("inf"),
        )
        if nearest < time.time() + 30:
            _ = refresh_routes()

    temp = _temp_path(target)
    state_path = _state_path(target)
    completed = _load_state(state_path, manifest) if temp.exists() else set()
    if not temp.exists():
        state_path.unlink(missing_ok=True)
    fd = os.open(
        temp,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.ftruncate(fd, manifest.size)
    except Exception:
        os.close(fd)
        raise
    lock = threading.Lock()
    remaining = [i for i in range(manifest.chunk_count) if i not in completed]
    resumed = len(completed)
    bytes_from_peers = 0
    bytes_from_server = 0
    chunks_from_peers = 0
    chunks_from_server = 0
    used_peers: set[str] = set()
    downloaded_bytes = sum(_chunk_length(manifest, i) for i in completed)
    if progress is not None:
        progress(downloaded_bytes, manifest.size)

    def fetch(index: int) -> tuple[int, bytes, bool, str | None]:
        expected = bytes.fromhex(manifest.chunk_hashes[index])
        offset = index * manifest.chunk_size
        length = _chunk_length(manifest, index)
        last_error: Exception | None = None
        for attempt in range(max(0, chunk_retries) + 1):
            current = routes
            if current:
                start = index % len(current)
                ordered = current[start:] + current[:start]
            else:
                ordered = []
            for route in ordered:
                try:
                    data = _fetch_peer_chunk(
                        client, route, manifest.hash, index, expected, manifest.chunk_size
                    )
                    if len(data) != length:
                        raise P2PIntegrityError("peer chunk length mismatch")
                    return offset, data, True, str(route.peer_id)
                except P2PTicketError as exc:
                    last_error = exc
                    _ = refresh_routes()
                except (P2PError, P2PIntegrityError, APIError, httpx.HTTPError, ValueError) as exc:
                    last_error = exc
            if attempt < chunk_retries:
                time.sleep(min(0.5 * (2**attempt), 2.0))
        if share_token is not None:
            raise P2PError(f"share chunk {index} failed: {last_error}")
        if not fallback:
            raise P2PError(f"chunk {index} failed: {last_error}")
        data = _fetch_server_chunk(
            client,
            str(file_id) if file_id else None,
            share_token,
            offset,
            length,
            share_password=share_password,
        )
        if hashlib.sha256(data).digest() != expected:
            raise P2PIntegrityError(f"server fallback chunk {index} checksum mismatch")
        return offset, data, False, None

    workers = max(1, min(max_parallel, 16, len(remaining) or 1))
    try:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="png123-p2p") as pool:
            futures = {pool.submit(fetch, index): index for index in remaining}
            for future in as_completed(futures):
                offset, data, from_peer, peer_id = future.result()
                _ = os.pwrite(fd, data, offset)
                with lock:
                    completed.add(futures[future])
                    if from_peer:
                        bytes_from_peers += len(data)
                        chunks_from_peers += 1
                        if peer_id:
                            used_peers.add(peer_id)
                    else:
                        bytes_from_server += len(data)
                        chunks_from_server += 1
                    _save_state(state_path, manifest, completed)
                    downloaded_bytes += len(data)
                    if progress is not None:
                        progress(downloaded_bytes, manifest.size)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        if share_token is not None and fallback:
            temp.unlink(missing_ok=True)
            state_path.unlink(missing_ok=True)
            return _download_share_whole(
                client, share_token, target, manifest.size, password=share_password
            )
        raise
    os.close(fd)
    if _sha256_file(temp) != manifest.hash:
        temp.unlink(missing_ok=True)
        state_path.unlink(missing_ok=True)
        if share_token is not None and fallback:
            return _download_share_whole(
                client, share_token, target, manifest.size, password=share_password
            )
        raise P2PIntegrityError("assembled file checksum mismatch")
    os.replace(temp, target)
    os.chmod(target, 0o600)
    state_path.unlink(missing_ok=True)
    if peer is not None:
        with contextlib.suppress(Exception):
            peer.cache_file(target, content_hash=manifest.hash)
    return P2PDownloadResult(
        destination=str(target),
        size=manifest.size,
        bytes_from_peers=bytes_from_peers,
        bytes_from_server=bytes_from_server,
        chunks_from_peers=chunks_from_peers,
        chunks_from_server=chunks_from_server,
        peers_used=len(used_peers),
        resumed_chunks=resumed,
    )


def _chunk_length(manifest: P2PManifest, index: int) -> int:
    return min(manifest.chunk_size, manifest.size - index * manifest.chunk_size)
