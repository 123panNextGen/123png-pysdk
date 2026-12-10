from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from png123 import APIError, AsyncClient, NotModifiedError

from .conftest import (
    FILE_ID,
    KEY_ID,
    UPLOAD_ID,
    api_key_payload,
    auth_payload,
    file_payload,
    json_response,
    upload_payload,
    user_payload,
)


def async_client(handler: Any, **kwargs: Any) -> AsyncClient:
    return AsyncClient(
        "https://api.test",
        token=kwargs.pop("token", "pnk_test"),
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


async def test_async_health_and_auth() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/healthz":
            return json_response(request, payload={"status": "ok", "version": "1"})
        if request.url.path == "/api/v1/me":
            return json_response(request, payload=user_payload())
        return json_response(request, status=404)

    async with async_client(handler) as client:
        health = await client.health()
        assert health.status == "ok"
        assert (await client.get_me()).username == "alice"
        assert seen[-1].headers["Authorization"] == "Bearer pnk_test"

    async with async_client(handler, auth_style="header", token="pnk_header") as client:
        _ = await client.health()
        assert seen[-1].headers["X-API-Key"] == "pnk_header"


async def test_async_register_and_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/register":
            return json_response(request, status=201, payload=auth_payload("ses_async"))
        if request.url.path == "/api/v1/files/x":
            return json_response(
                request,
                status=400,
                payload={"error": {"code": "invalid_request", "message": "bad id"}},
            )
        return json_response(request, status=404)

    async with async_client(handler) as client:
        result = await client.register("alice", "password123")
        assert result.session.token == "ses_async"
        assert client.token == "ses_async"
        with pytest.raises(APIError) as exc:
            _ = await client.get_file("x")
        assert exc.value.code == "invalid_request"


async def test_async_upload_download_and_stream(tmp_path: Path) -> None:
    uploaded: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/files":
            uploaded.append(request.read())
            return json_response(request, status=201, payload=file_payload(size=4))
        if request.url.path.endswith("/content") and request.method == "GET":
            if request.headers.get("If-None-Match") == '"same"':
                return httpx.Response(304, request=request)
            return httpx.Response(200, content=b"data", request=request)
        return json_response(request, status=404)

    async with async_client(handler) as client:
        _ = await client.upload_file("a.bin", b"data")
        assert uploaded == [b"data"]
        assert await client.download_file(FILE_ID) == b"data"
        assert await client.download_file(FILE_ID, if_none_match='"same"') is None
        with pytest.raises(NotModifiedError):
            async with client.open_file(FILE_ID, if_none_match='"same"'):
                pass
        destination = tmp_path / "out.bin"
        assert await client.download_file_to(FILE_ID, destination) is True
        assert destination.read_bytes() == b"data"


async def test_async_api_keys_and_pagination() -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/me/api-keys" and request.method == "POST":
            calls.append(json.loads(request.content))
            return json_response(
                request,
                status=201,
                payload={"key": api_key_payload(), "token": "pnk_new"},
            )
        if request.url.path.endswith("/rotate"):
            calls.append(json.loads(request.content))
            return json_response(
                request,
                status=201,
                payload={"key": api_key_payload(), "token": "pnk_rotated"},
            )
        if request.url.path == "/api/v1/files":
            cursor = request.url.params.get("cursor")
            if cursor:
                return json_response(request, payload={"items": [file_payload(name="two")]})
            return json_response(
                request, payload={"items": [file_payload()], "next_cursor": "next"}
            )
        return json_response(request, status=404)

    async with async_client(handler) as client:
        _ = await client.create_api_key("ci", expires_in_seconds=60)
        assert calls[-1] == {"name": "ci", "expires_in_seconds": 60}
        _ = await client.rotate_api_key(KEY_ID)
        assert calls[-1] == {}
        names = [file.name async for file in client.iter_files()]
        assert names == ["hello.txt", "two"]


async def test_async_multipart_resume() -> None:
    parts: dict[int, bytes] = {}
    uploaded: list[int] = []

    def session() -> dict[str, Any]:
        meta = [
            {
                "part_number": n,
                "size": len(data),
                "hash": "b" * 64,
                "etag": '"b"',
                "created_at": "2026-01-02T03:04:05Z",
            }
            for n, data in sorted(parts.items())
        ]
        return upload_payload(
            uploaded_bytes=sum(len(v) for v in parts.values()),
            parts=meta,
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/uploads":
            return json_response(request, status=201, payload=session())
        if request.method == "GET" and request.url.path == f"/api/v1/uploads/{UPLOAD_ID}":
            return json_response(request, payload=session())
        if request.method == "PUT":
            n = int(request.url.path.rsplit("/", 1)[1])
            parts[n] = request.read()
            uploaded.append(n)
            return json_response(
                request,
                payload={
                    "part_number": n,
                    "size": len(parts[n]),
                    "hash": "b" * 64,
                    "etag": '"b"',
                    "created_at": "2026-01-02T03:04:05Z",
                },
            )
        if request.method == "POST" and request.url.path.endswith("/complete"):
            return json_response(request, status=201, payload=file_payload())
        return json_response(request, status=404)

    async with async_client(handler) as client:
        _ = await client.upload_multipart("big.bin", b"abcdef", part_size=2)
        assert uploaded == [1, 2, 3]
        uploaded.clear()
        parts.clear()
        parts[1] = b"ab"
        _ = await client.upload_multipart("big.bin", b"abcdef", upload_id=UPLOAD_ID)
        assert uploaded == [2, 3]


async def test_async_retries_idempotent_only() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.url.path == "/healthz":
            if len([c for c in calls if c == "GET"]) < 2:
                return json_response(request, status=503, payload={"error": "busy"})
            return json_response(request, payload={"status": "ok"})
        return json_response(request, status=503, payload={"error": "busy"})

    async with async_client(handler, max_retries=2, retry_backoff=0) as client:
        assert (await client.health()).status == "ok"
        assert len([c for c in calls if c == "GET"]) == 2
        with pytest.raises(APIError):
            await client.create_api_key("ci")
        assert [c for c in calls if c == "POST"] == ["POST"]


async def test_async_download_share_to(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"shared-data", request=request)

    async with async_client(handler) as client:
        destination = tmp_path / "shared.bin"
        assert await client.download_share_to("shr_token", destination) is True
        assert destination.read_bytes() == b"shared-data"


async def test_async_streaming_error_body_is_parsed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(
            request,
            status=410,
            payload={"error": {"code": "gone", "message": "share exhausted"}},
        )

    async with async_client(handler) as client:
        with pytest.raises(APIError) as exc:
            _ = await client.download_share("shr_token")
        assert exc.value.status_code == 410
        assert exc.value.code == "gone"


async def test_async_p2p_control_methods() -> None:
    peer_id = "77777777-7777-4777-8777-777777777777"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/p2p/peers":
            if request.method == "POST":
                return json_response(
                    request,
                    status=201,
                    payload={
                        "peer": {
                            "id": peer_id,
                            "name": "laptop",
                            "endpoint": "http://127.0.0.1:9000",
                            "public_key": "A" * 43,
                            "created_at": "2026-01-02T03:04:05Z",
                            "last_seen_at": "2026-01-02T03:04:05Z",
                            "expires_at": "2026-01-02T03:09:05Z",
                            "cached_count": 1,
                        },
                        "server_public_key": "B" * 43,
                        "server_key_id": "key1",
                    },
                )
            return json_response(
                request,
                payload={
                    "items": [
                        {
                            "id": peer_id,
                            "name": "laptop",
                            "endpoint": "http://127.0.0.1:9000",
                            "public_key": "A" * 43,
                            "created_at": "2026-01-02T03:04:05Z",
                            "last_seen_at": "2026-01-02T03:04:05Z",
                            "expires_at": "2026-01-02T03:09:05Z",
                            "cached_count": 1,
                        }
                    ]
                },
            )
        if request.url.path.endswith("/p2p"):
            return json_response(
                request,
                payload={
                    "file_id": str(FILE_ID),
                    "hash": "a" * 64,
                    "size": 8,
                    "chunk_size": 4,
                    "chunk_count": 2,
                    "chunk_hashes": ["b" * 64, "c" * 64],
                    "manifest_etag": "d" * 64,
                    "peers": [],
                },
            )
        if request.method == "DELETE":
            return httpx.Response(204, request=request)
        return json_response(request, status=404)

    async with async_client(handler) as client:
        reg = await client.register_peer("laptop", "http://127.0.0.1:9000", "A" * 43, ["a" * 64])
        assert reg.peer.id.hex == peer_id.replace("-", "")
        peers = await client.list_peers()
        assert peers[0].cached_count == 1
        manifest = await client.get_p2p_manifest(FILE_ID)
        assert manifest.chunk_count == 2
        await client.delete_peer(peer_id)


async def test_async_share_password() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/v1/files/{FILE_ID}/shares":
            assert json.loads(request.content)["password"] == "secret123"
            return json_response(
                request,
                status=201,
                payload={
                    "share": {
                        "id": "55555555-5555-4555-8555-555555555555",
                        "file_id": str(FILE_ID),
                        "token_prefix": "shr_ab",
                        "max_downloads": 1,
                        "download_count": 0,
                        "password_protected": True,
                        "created_at": "2026-01-02T03:04:05Z",
                        "active": True,
                    },
                    "token": "shr_token",
                    "url": "/api/v1/shares/shr_token/content",
                },
            )
        if request.url.path == "/api/v1/shares/shr_token/content":
            assert request.headers.get("X-Share-Password") == "secret123"
            return httpx.Response(200, content=b"protected", request=request)
        if request.url.path == "/api/v1/shares/shr_token/p2p":
            assert request.headers.get("X-Share-Password") == "secret123"
            return json_response(
                request,
                payload={
                    "file_id": str(FILE_ID),
                    "hash": "a" * 64,
                    "size": 9,
                    "chunk_size": 4,
                    "chunk_count": 3,
                    "chunk_hashes": ["b" * 64, "c" * 64, "d" * 64],
                    "manifest_etag": "e" * 64,
                    "peers": [],
                },
            )
        return json_response(request, status=404)

    async with async_client(handler) as client:
        created = await client.create_share(FILE_ID, password="secret123")
        assert created.share.password_protected
        assert await client.download_share(created.token, password="secret123") == b"protected"
        manifest = await client.get_share_p2p_manifest(created.token, password="secret123")
        assert manifest.chunk_count == 3


async def test_async_login_session_management() -> None:
    session_id = "88888888-8888-4888-8888-888888888888"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/me/sessions" and request.method == "GET":
            return json_response(
                request,
                payload={
                    "items": [
                        {
                            "id": session_id,
                            "created_at": "2026-01-02T03:04:05Z",
                            "expires_at": "2026-01-02T04:04:05Z",
                            "last_seen_at": None,
                            "user_agent": "pytest",
                            "remote_addr": "127.0.0.1",
                            "current": True,
                        }
                    ]
                },
            )
        if request.url.path == "/api/v1/me/sessions" and request.method == "DELETE":
            return json_response(request, payload={"revoked": 1})
        if request.url.path == f"/api/v1/me/sessions/{session_id}":
            return httpx.Response(204, request=request)
        return json_response(request, status=404)

    async with async_client(handler) as client:
        sessions = await client.list_sessions()
        assert sessions[0].id.hex == session_id.replace("-", "")
        await client.revoke_session(session_id)
        assert await client.revoke_other_sessions() == 1
