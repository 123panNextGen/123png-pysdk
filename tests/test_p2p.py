from __future__ import annotations

import hashlib
import struct
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from png123 import Client
from png123.errors import P2PError, P2PIntegrityError
from png123.models import P2PManifest, P2PPeerRoute
from png123.p2p import (
    TICKET_KDF_INFO,
    PeerNode,
    _b64d,
    _b64e,
    _peer_allowed,
    _PeerHTTPServer,
    _validate_manifest,
    download_p2p,
    parse_ticket,
)


def make_ticket(
    server_key: Ed25519PrivateKey,
    peer_public: X25519PublicKey,
    peer_id: uuid.UUID,
    file_hash: str,
    chunk_size: int,
    chunk_count: int,
    content_key: bytes,
    *,
    expires_in: int = 300,
) -> tuple[str, bytes]:
    ephemeral = X25519PrivateKey.generate()
    shared = ephemeral.exchange(peer_public)
    wrapping = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=TICKET_KDF_INFO).derive(
        shared
    )
    nonce = b"n" * 12
    wrapped = AESGCM(wrapping).encrypt(nonce, content_key, None)
    payload = (
        b"\x01"
        + peer_id.bytes
        + bytes.fromhex(file_hash)
        + struct.pack(">IIq", chunk_size, chunk_count, int(time.time()) + expires_in)
        + ephemeral.public_key().public_bytes_raw()
        + nonce
        + wrapped
    )
    return _b64e(payload + server_key.sign(payload)), payload


def test_parse_ticket_and_unwrap() -> None:
    server = Ed25519PrivateKey.generate()
    peer = X25519PrivateKey.generate()
    content_key = b"k" * 32
    ticket, payload = make_ticket(
        server,
        peer.public_key(),
        uuid.UUID("11111111-1111-4111-8111-111111111111"),
        "a" * 64,
        4,
        3,
        content_key,
    )
    parsed = parse_ticket(ticket, _b64e(server.public_key().public_bytes_raw()))
    assert parsed.peer_id == uuid.UUID("11111111-1111-4111-8111-111111111111")
    assert parsed.chunk_size == 4
    assert parsed.chunk_count == 3
    assert len(payload) == 157
    from png123.p2p import _unwrap_content_key

    assert _unwrap_content_key(parsed, peer) == content_key


def test_manifest_validation_and_private_peer_policy() -> None:
    good = P2PManifest(
        file_id=uuid.uuid4(),
        hash="a" * 64,
        size=5,
        chunk_size=2,
        chunk_count=3,
        chunk_hashes=["b" * 64] * 3,
        manifest_etag="c" * 64,
        peers=[],
    )
    _validate_manifest(good)
    with pytest.raises(P2PIntegrityError):
        _validate_manifest(
            P2PManifest(
                file_id=good.file_id,
                hash=good.hash,
                size=5,
                chunk_size=2,
                chunk_count=2,
                chunk_hashes=["b" * 64] * 2,
                manifest_etag=good.manifest_etag,
                peers=[],
            )
        )
    assert not _peer_allowed("http://127.0.0.1:8080", False)
    assert _peer_allowed("http://127.0.0.1:8080", True)
    assert not _peer_allowed("http://user:pass@example.com", True)
    assert not _peer_allowed("ftp://example.com", True)


class _Control:
    trust_env = False

    def __init__(self, manifest: P2PManifest, content: bytes = b"") -> None:
        self.manifest = manifest
        self.content = content

    def get_p2p_manifest(self, _file_id: Any) -> P2PManifest:
        return self.manifest

    def get_share_p2p_manifest(self, _token: str, *, password: str | None = None) -> P2PManifest:
        self.seen_password = password
        return self.manifest

    def _request(self, _method: str, _path: str, **kwargs: Any) -> Any:
        raw_range = kwargs.get("headers", {}).get("Range", "")
        start = int(raw_range.split("=")[1].split("-")[0])
        end = int(raw_range.split("-")[1])

        class Response:
            status_code = 206
            content = self.content[start : end + 1]

        return Response()

    def download_file_to(self, _file_id: Any, destination: Path) -> bool:
        Path(destination).write_bytes(self.content)
        return True

    def download_share_to(
        self, _token: str, destination: Path, *, password: str | None = None
    ) -> bool:
        self.seen_password = password
        Path(destination).write_bytes(self.content)
        return True


@pytest.fixture
def peer_server(
    tmp_path: Path,
) -> Iterator[tuple[PeerNode, _PeerHTTPServer, str, Ed25519PrivateKey]]:
    node = PeerNode(
        "https://api.test",
        "pnk_test",
        cache_dir=tmp_path / "cache",
        client=Client("https://api.test", trust_env=False),
    )
    source = tmp_path / "source.bin"
    source.write_bytes(b"hello p2p world")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    _ = node.cache_file(source, content_hash=digest)
    server = _PeerHTTPServer(("127.0.0.1", 0), node)
    node.peer_id = uuid.uuid4()
    node.endpoint = f"http://127.0.0.1:{server.server_address[1]}"
    node.server_public_key = _b64e(Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    # Replace with a known server key used to sign test tickets.
    server_key = Ed25519PrivateKey.generate()
    node.server_public_key = _b64e(server_key.public_key().public_bytes_raw())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield node, server, digest, server_key
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_peer_serves_encrypted_verified_chunk(
    peer_server: tuple[PeerNode, _PeerHTTPServer, str, Ed25519PrivateKey],
    tmp_path: Path,
) -> None:
    node, _server, digest, server_key = peer_server
    content = b"hello p2p world"
    content_key = b"k" * 32
    ticket, _ = make_ticket(
        server_key,
        X25519PublicKey.from_public_bytes(_b64d(node.public_key)),
        cast(uuid.UUID, node.peer_id),
        digest,
        4,
        4,
        content_key,
    )
    manifest = P2PManifest(
        file_id=uuid.uuid4(),
        hash=digest,
        size=len(content),
        chunk_size=4,
        chunk_count=4,
        chunk_hashes=[
            hashlib.sha256(content[i : i + 4]).hexdigest() for i in range(0, len(content), 4)
        ],
        manifest_etag="e" * 64,
        peers=[
            P2PPeerRoute(
                peer_id=cast(uuid.UUID, node.peer_id),
                name="peer",
                endpoint=cast(str, node.endpoint),
                ticket=ticket,
                key=_b64e(content_key),
                expires_at=None,
            )
        ],
    )
    destination = tmp_path / "out.bin"
    result = download_p2p(
        cast(Any, _Control(manifest)),
        "file-id",
        destination,
        share_token=None,
        share_password=None,
        allow_private_peers=True,
        max_parallel=2,
        chunk_retries=0,
        fallback=False,
        progress=None,
        peer=None,
    )
    assert destination.read_bytes() == content
    assert result.bytes_from_peers == len(content)
    assert result.chunks_from_peers == 4


def test_download_falls_back_to_server(tmp_path: Path) -> None:
    content = b"server fallback data"
    digest = hashlib.sha256(content).hexdigest()
    manifest = P2PManifest(
        file_id=uuid.uuid4(),
        hash=digest,
        size=len(content),
        chunk_size=4,
        chunk_count=(len(content) + 3) // 4,
        chunk_hashes=[
            hashlib.sha256(content[i : i + 4]).hexdigest() for i in range(0, len(content), 4)
        ],
        manifest_etag="e" * 64,
        peers=[],
    )
    destination = tmp_path / "fallback.bin"
    result = download_p2p(
        cast(Any, _Control(manifest, content)),
        "file-id",
        destination,
        share_token=None,
        share_password=None,
        allow_private_peers=True,
        max_parallel=2,
        chunk_retries=0,
        fallback=True,
        progress=None,
        peer=None,
    )
    assert destination.read_bytes() == content
    assert result.bytes_from_server == len(content)
    assert result.chunks_from_server == manifest.chunk_count


def test_peer_rejects_wrong_expected_chunk(
    peer_server: tuple[PeerNode, _PeerHTTPServer, str, Ed25519PrivateKey],
    tmp_path: Path,
) -> None:
    node, _server, digest, server_key = peer_server
    ticket, _ = make_ticket(
        server_key,
        X25519PublicKey.from_public_bytes(_b64d(node.public_key)),
        cast(uuid.UUID, node.peer_id),
        digest,
        4,
        4,
        b"k" * 32,
    )
    manifest = P2PManifest(
        file_id=uuid.uuid4(),
        hash=digest,
        size=15,
        chunk_size=4,
        chunk_count=4,
        chunk_hashes=["0" * 64] * 4,
        manifest_etag="e" * 64,
        peers=[
            P2PPeerRoute(
                peer_id=cast(uuid.UUID, node.peer_id),
                name="peer",
                endpoint=cast(str, node.endpoint),
                ticket=ticket,
                key=_b64e(b"k" * 32),
                expires_at=None,
            )
        ],
    )
    with pytest.raises(P2PError):
        _ = download_p2p(
            cast(Any, _Control(manifest)),
            "file-id",
            tmp_path / "never-written.bin",
            share_token=None,
            share_password=None,
            allow_private_peers=True,
            max_parallel=1,
            chunk_retries=0,
            fallback=False,
            progress=None,
            peer=None,
        )


def test_download_falls_back_when_p2p_disabled(tmp_path: Path) -> None:
    from png123.errors import APIError

    class Disabled:
        trust_env = False
        content = b"normal download"

        def get_p2p_manifest(self, _file_id: Any) -> P2PManifest:
            raise APIError(404, "p2p_disabled", "disabled")

        def download_file_to(self, _file_id: Any, destination: Path) -> bool:
            Path(destination).write_bytes(self.content)
            return True

    destination = tmp_path / "normal.bin"
    result = download_p2p(
        cast(Any, Disabled()),
        "file-id",
        destination,
        share_token=None,
        share_password=None,
        allow_private_peers=False,
        max_parallel=1,
        chunk_retries=0,
        fallback=True,
        progress=None,
        peer=None,
    )
    assert destination.read_bytes() == b"normal download"
    assert result.bytes_from_server == len(b"normal download")


def test_download_resumes_completed_chunks(tmp_path: Path) -> None:
    from png123.p2p import _save_state, _temp_path

    content = b"resume p2p data"
    digest = hashlib.sha256(content).hexdigest()
    manifest = P2PManifest(
        file_id=uuid.uuid4(),
        hash=digest,
        size=len(content),
        chunk_size=4,
        chunk_count=(len(content) + 3) // 4,
        chunk_hashes=[
            hashlib.sha256(content[i : i + 4]).hexdigest() for i in range(0, len(content), 4)
        ],
        manifest_etag="f" * 64,
        peers=[],
    )
    destination = tmp_path / "resume.bin"
    temp = _temp_path(destination)
    temp.write_bytes(content)
    _save_state(destination.with_name(destination.name + ".p2p.json"), manifest, {0})
    result = download_p2p(
        cast(Any, _Control(manifest, content)),
        "file-id",
        destination,
        share_token=None,
        share_password=None,
        allow_private_peers=True,
        max_parallel=2,
        chunk_retries=0,
        fallback=True,
        progress=None,
        peer=None,
    )
    assert destination.read_bytes() == content
    assert result.resumed_chunks == 1


def test_share_fallback_uses_one_server_request(tmp_path: Path) -> None:
    content = b"share fallback"
    digest = hashlib.sha256(content).hexdigest()
    manifest = P2PManifest(
        file_id=uuid.uuid4(),
        hash=digest,
        size=len(content),
        chunk_size=4,
        chunk_count=(len(content) + 3) // 4,
        chunk_hashes=[
            hashlib.sha256(content[i : i + 4]).hexdigest() for i in range(0, len(content), 4)
        ],
        manifest_etag="a" * 64,
        peers=[],
    )
    destination = tmp_path / "share.bin"
    control = _Control(manifest, content)
    result = download_p2p(
        cast(Any, control),
        None,
        destination,
        share_token="shr_token",
        share_password="secret123",
        allow_private_peers=True,
        max_parallel=2,
        chunk_retries=0,
        fallback=True,
        progress=None,
        peer=None,
    )
    assert destination.read_bytes() == content
    assert result.bytes_from_server == len(content)
    assert control.seen_password == "secret123"


def test_peer_cache_eviction(tmp_path: Path) -> None:
    node = PeerNode(
        "https://api.test",
        "pnk_test",
        cache_dir=tmp_path / "cache",
        max_cache_bytes=10,
        client=Client("https://api.test", trust_env=False),
    )
    first = tmp_path / "first.bin"
    first.write_bytes(b"12345678")
    second = tmp_path / "second.bin"
    second.write_bytes(b"abcdefgh")
    _ = node.cache_file(first)
    time.sleep(0.01)
    _ = node.cache_file(second)
    assert node.cached_bytes <= 10
    assert len(node.cached_hashes) == 1
    too_big = tmp_path / "too-big.bin"
    too_big.write_bytes(b"x" * 11)
    with pytest.raises(ValueError):
        _ = node.cache_file(too_big)


def test_peer_cli_parser() -> None:
    from png123.peer import _parse_listen, build_parser

    parser = build_parser()
    args = parser.parse_args(
        [
            "--base-url",
            "https://api.test",
            "--token",
            "pnk_test",
            "--cache-dir",
            "/tmp/cache",
            "--listen",
            "0.0.0.0:9443",
            "--seed",
            "a.bin",
            "--seed",
            "b.bin",
        ]
    )
    assert args.listen == ("0.0.0.0", 9443)
    assert args.seed == ["a.bin", "b.bin"]
    assert _parse_listen("127.0.0.1:0") == ("127.0.0.1", 0)
    import argparse

    with pytest.raises(argparse.ArgumentTypeError):
        _parse_listen("bad")


def test_download_refreshes_expired_ticket(
    peer_server: tuple[PeerNode, _PeerHTTPServer, str, Ed25519PrivateKey],
    tmp_path: Path,
) -> None:
    node, _server, digest, server_key = peer_server
    content = b"hello p2p world"
    content_key = b"r" * 32
    ticket, _ = make_ticket(
        server_key,
        X25519PublicKey.from_public_bytes(_b64d(node.public_key)),
        cast(uuid.UUID, node.peer_id),
        digest,
        4,
        (len(content) + 3) // 4,
        content_key,
    )
    hashes = [hashlib.sha256(content[i : i + 4]).hexdigest() for i in range(0, len(content), 4)]
    base = P2PManifest(
        file_id=uuid.uuid4(),
        hash=digest,
        size=len(content),
        chunk_size=4,
        chunk_count=len(hashes),
        chunk_hashes=hashes,
        manifest_etag="refresh-etag",
        peers=[],
    )
    bad_route = P2PPeerRoute(
        peer_id=cast(uuid.UUID, node.peer_id),
        name="peer",
        endpoint=cast(str, node.endpoint),
        ticket="not-a-ticket",
        key=_b64e(content_key),
        expires_at=None,
    )
    good_route = P2PPeerRoute(
        peer_id=cast(uuid.UUID, node.peer_id),
        name="peer",
        endpoint=cast(str, node.endpoint),
        ticket=ticket,
        key=_b64e(content_key),
        expires_at=None,
    )
    first = replace(base, peers=[bad_route])
    second = replace(base, peers=[good_route])

    class Refreshing(_Control):
        def __init__(self) -> None:
            super().__init__(first, content)
            self.calls = 0

        def get_p2p_manifest(self, _file_id: Any) -> P2PManifest:
            self.calls += 1
            return second if self.calls > 1 else first

    control = Refreshing()
    destination = tmp_path / "refresh.bin"
    result = download_p2p(
        cast(Any, control),
        "file-id",
        destination,
        share_token=None,
        share_password=None,
        allow_private_peers=True,
        max_parallel=1,
        chunk_retries=1,
        fallback=False,
        progress=None,
        peer=None,
    )
    assert destination.read_bytes() == content
    assert result.bytes_from_peers == len(content)
    assert control.calls >= 2
