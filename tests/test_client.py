from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from png123 import APIError, NotModifiedError

from .conftest import (
    FILE_ID,
    KEY_ID,
    NOW,
    SHARE_ID,
    UPLOAD_ID,
    api_key_payload,
    auth_payload,
    file_payload,
    json_response,
    upload_payload,
)


def test_auth_header_and_bearer(make_client: Any) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response(request, payload={"status": "ok"})

    client = make_client(handler)
    assert client.health().status == "ok"
    assert seen[-1].headers["Authorization"] == "Bearer pnk_test"

    header_client = make_client(handler, auth_style="header", token="pnk_header")
    assert header_client.ready() is True
    assert seen[-1].headers["X-API-Key"] == "pnk_header"
    assert "Authorization" not in seen[-1].headers


def test_health_ready_metrics_whoami(make_client: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return json_response(
                request, payload={"status": "ok", "version": "1.2", "commit": "abc"}
            )
        if request.url.path == "/readyz":
            return json_response(request, status=503, payload={"status": "not_ready"})
        if request.url.path == "/metrics":
            return httpx.Response(200, text="http_requests_total 1\n", request=request)
        if request.url.path == "/api/v1/whoami":
            return json_response(
                request,
                payload={
                    "user_id": str(FILE_ID),
                    "username": "alice",
                    "is_admin": True,
                    "auth_method": "api_key",
                    "key_id": str(KEY_ID),
                    "name": "ci",
                    "scopes": ["read", "admin"],
                },
            )
        return json_response(request, status=404)

    client = make_client(handler)
    health = client.health()
    assert health.version == "1.2" and health.commit == "abc"
    assert client.ready() is False
    assert "http_requests_total" in client.metrics()
    who = client.whoami()
    assert who.is_admin is True and who.key_id == KEY_ID and who.auth_method == "api_key"


def test_register_login_logout_update_token(make_client: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/register":
            body = json.loads(request.content)
            assert body == {"username": "alice", "password": "password123", "email": "a@b.c"}
            return json_response(request, status=201, payload=auth_payload("ses_new"))
        if request.url.path == "/api/v1/auth/login":
            assert json.loads(request.content) == {"login": "alice", "password": "password123"}
            return json_response(request, payload=auth_payload("ses_login"))
        if request.url.path == "/api/v1/auth/logout":
            assert request.headers["Authorization"] == "Bearer ses_login"
            return httpx.Response(204, request=request)
        return json_response(request, status=404)

    client = make_client(handler)
    result = client.register("alice", "password123", email="a@b.c")
    assert result.session.token == "ses_new"
    assert client.token == "ses_new"
    _ = client.login("alice", "password123")
    assert client.token == "ses_login"
    client.logout()
    assert client.token is None


def test_api_errors_are_typed(make_client: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(
            request,
            status=404,
            payload={
                "error": {
                    "code": "not_found",
                    "message": "file not found",
                    "request_id": "req-1",
                }
            },
        )

    client = make_client(handler)
    with pytest.raises(APIError) as exc:
        _ = client.get_file("missing")
    err = exc.value
    assert err.status_code == 404
    assert err.code == "not_found"
    assert err.message == "file not found"
    assert err.request_id == "req-1"
    assert err.is_not_found is True
    assert client.probe_blob("a" * 64) is None


def test_upload_and_download(make_client: Any) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST" and request.url.path == "/api/v1/files":
            assert request.headers["X-File-Name"] == "hello.txt"
            assert request.headers["Content-Type"] == "text/plain"
            assert request.content == b"hello"
            return json_response(request, status=201, payload=file_payload())
        if request.method == "GET" and request.url.path.endswith("/content"):
            assert request.headers["Range"] == "bytes=0-1"
            return httpx.Response(
                206,
                content=b"he",
                headers={"ETag": '"' + "a" * 64 + '"', "Content-Range": "bytes 0-1/5"},
                request=request,
            )
        if request.method == "HEAD" and request.url.path.endswith("/content"):
            return httpx.Response(
                200,
                headers={"Content-Length": "5", "ETag": '"' + "a" * 64 + '"'},
                request=request,
            )
        return json_response(request, status=404)

    client = make_client(handler)
    uploaded = client.upload_file("hello.txt", b"hello")
    assert uploaded.name == "hello.txt"
    assert client.download_file(FILE_ID, byte_range="bytes=0-1") == b"he"
    info = client.head_file(FILE_ID)
    assert info.content_length == 5
    assert info.etag == '"' + "a" * 64 + '"'


def test_upload_path_and_file_object(make_client: Any, tmp_path: Path) -> None:
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.read())
        return json_response(request, status=201, payload=file_payload())

    client = make_client(handler)
    path = tmp_path / "a.bin"
    _ = path.write_bytes(b"0123456789")
    _ = client.upload_file("a.bin", path)
    with path.open("rb") as handle:
        _ = client.upload_file("a.bin", handle)
    assert bodies == [b"0123456789", b"0123456789"]


def test_download_not_modified_and_share(make_client: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/v1/files/{FILE_ID}/content":
            return httpx.Response(304, request=request)
        if request.url.path == "/api/v1/shares/shr_token/content":
            assert "Authorization" not in request.headers
            return httpx.Response(200, content=b"shared", request=request)
        if request.url.path == f"/api/v1/files/{FILE_ID}/shares":
            return json_response(
                request,
                status=201,
                payload={
                    "share": {
                        "id": str(SHARE_ID),
                        "file_id": str(FILE_ID),
                        "token_prefix": "shr_ab",
                        "max_downloads": 0,
                        "download_count": 0,
                        "created_at": NOW,
                        "active": True,
                    },
                    "token": "shr_token",
                    "url": "/api/v1/shares/shr_token/content",
                },
            )
        return json_response(request, status=404)

    client = make_client(handler)
    assert client.download_file(FILE_ID, if_none_match='"x"') is None
    with pytest.raises(NotModifiedError), client.open_file(FILE_ID, if_none_match='"x"'):
        pass
    created = client.create_share(FILE_ID, expires_in_seconds=60, max_downloads=1)
    assert created.token == "shr_token"
    assert client.download_share(created.token) == b"shared"


def test_pagination_and_batch(make_client: Any) -> None:
    pages: dict[str, Any] = {
        "first": {
            "items": [file_payload(id=str(FILE_ID))],
            "next_cursor": "next",
        },
        "next": {"items": [file_payload(id="77777777-7777-4777-8777-777777777777")]},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/files":
            cursor = request.url.params.get("cursor")
            return json_response(request, payload=pages["next" if cursor else "first"])
        if request.url.path == "/api/v1/files/batch-delete":
            return json_response(
                request,
                payload={"deleted": [str(FILE_ID)], "errors": {"x": "not found"}},
            )
        if request.url.path == "/api/v1/files/batch-restore":
            return json_response(request, payload={"restored": [str(FILE_ID)]})
        return json_response(request, status=404)

    client = make_client(handler)
    files = list(client.iter_files())
    assert len(files) == 2
    assert files[0].id == FILE_ID
    result = client.batch_delete([FILE_ID], purge=True)
    assert result.deleted == [FILE_ID]
    assert result.errors == {"x": "not found"}
    restored = client.batch_restore([FILE_ID])
    assert restored.restored == [FILE_ID]


def test_api_keys_rotation_and_expiry(make_client: Any) -> None:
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
                payload={"key": api_key_payload(id=str(KEY_ID)), "token": "pnk_rotated"},
            )
        if request.url.path == "/api/v1/me/api-keys":
            return json_response(request, payload={"items": [api_key_payload()]})
        if request.method == "DELETE":
            return httpx.Response(204, request=request)
        return json_response(request, status=404)

    client = make_client(handler)
    created = client.create_api_key("ci", expires_in_seconds=3600)
    assert calls[-1]["expires_in_seconds"] == 3600
    assert created.token == "pnk_new"
    assert len(client.list_api_keys()) == 1
    _ = client.rotate_api_key(KEY_ID)
    assert calls[-1] == {}
    _ = client.rotate_api_key(KEY_ID, expires_in_seconds=0)
    assert calls[-1] == {"expires_in_seconds": 0}
    client.revoke_api_key(KEY_ID)


def test_multipart_and_resume(make_client: Any) -> None:
    parts: dict[int, bytes] = {}
    uploaded: list[int] = []
    completed: list[dict[str, Any]] = []

    def session(parts_data: dict[int, bytes]) -> dict[str, Any]:
        meta = [
            {
                "part_number": n,
                "size": len(data),
                "hash": "b" * 64,
                "etag": '"b"',
                "created_at": NOW,
            }
            for n, data in sorted(parts_data.items())
        ]
        return upload_payload(
            uploaded_bytes=sum(len(v) for v in parts_data.values()),
            parts=meta,
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/uploads":
            body = json.loads(request.content)
            assert body["size"] == 6 and body["part_size"] == 2
            return json_response(request, status=201, payload=session({}))
        if request.method == "GET" and request.url.path == f"/api/v1/uploads/{UPLOAD_ID}":
            return json_response(request, payload=session(parts))
        if request.method == "PUT" and "/parts/" in request.url.path:
            n = int(request.url.path.rsplit("/", 1)[1])
            parts[n] = request.content
            uploaded.append(n)
            return json_response(
                request,
                payload={
                    "part_number": n,
                    "size": len(request.content),
                    "hash": "b" * 64,
                    "etag": '"b"',
                    "created_at": NOW,
                },
            )
        if request.method == "POST" and request.url.path.endswith("/complete"):
            completed.append(json.loads(request.content))
            return json_response(request, status=201, payload=file_payload())
        return json_response(request, status=404)

    client = make_client(handler)
    result = client.upload_multipart("big.bin", b"abcdef", part_size=2)
    assert result.id == FILE_ID
    assert uploaded == [1, 2, 3]
    assert parts == {1: b"ab", 2: b"cd", 3: b"ef"}
    assert completed == [{}]

    # Resume: keep part 1 and re-upload only the missing parts.
    uploaded.clear()
    parts.clear()
    parts[1] = b"ab"
    _ = client.upload_multipart("big.bin", b"abcdef", upload_id=UPLOAD_ID)
    assert uploaded == [2, 3]


def test_retries_idempotent_requests_only(make_client: Any) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.url.path == "/healthz":
            if len([c for c in calls if c == "GET"]) < 3:
                return json_response(request, status=503, payload={"error": "busy"})
            return json_response(request, payload={"status": "ok"})
        if request.url.path == "/api/v1/files":
            return json_response(request, status=503, payload={"error": "busy"})
        return json_response(request, status=404)

    client = make_client(handler, max_retries=2, retry_backoff=0)
    assert client.health().status == "ok"
    assert len([c for c in calls if c == "GET"]) == 3

    with pytest.raises(APIError) as exc:
        _ = client.upload_file("x.txt", b"x")
    assert exc.value.status_code == 503
    assert [c for c in calls if c == "POST"] == ["POST"]


def test_download_share_to(make_client: Any, tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/shares/shr_token/content":
            return httpx.Response(200, content=b"shared-data", request=request)
        return json_response(request, status=404)

    client = make_client(handler)
    destination = tmp_path / "shared.bin"
    assert client.download_share_to("shr_token", destination) is True
    assert destination.read_bytes() == b"shared-data"


def test_streaming_error_body_is_parsed(make_client: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(
            request,
            status=410,
            payload={
                "error": {
                    "code": "gone",
                    "message": "share exhausted",
                    "request_id": "req-gone",
                }
            },
        )

    client = make_client(handler)
    with pytest.raises(APIError) as exc:
        _ = client.download_share("shr_token")
    assert exc.value.status_code == 410
    assert exc.value.code == "gone"
    assert exc.value.request_id == "req-gone"


def test_share_password_and_p2p_manifest(make_client: Any) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == f"/api/v1/files/{FILE_ID}/shares":
            body = json.loads(request.content)
            assert body["password"] == "secret123"
            return json_response(
                request,
                status=201,
                payload={
                    "share": {
                        "id": str(SHARE_ID),
                        "file_id": str(FILE_ID),
                        "token_prefix": "shr_ab",
                        "max_downloads": 1,
                        "download_count": 0,
                        "password_protected": True,
                        "created_at": NOW,
                        "active": True,
                    },
                    "token": "shr_token",
                    "url": "/api/v1/shares/shr_token/content",
                },
            )
        if request.url.path == "/api/v1/shares/shr_token/content":
            if request.headers.get("X-Share-Password") != "secret123":
                return json_response(
                    request,
                    status=401,
                    payload={"error": {"code": "share_password_required", "message": "password"}},
                )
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

    client = make_client(handler)
    created = client.create_share(FILE_ID, max_downloads=1, password="secret123")
    assert created.share.password_protected is True
    with pytest.raises(APIError) as exc:
        _ = client.download_share(created.token)
    assert exc.value.code == "share_password_required"
    assert client.download_share(created.token, password="secret123") == b"protected"
    with client.open_share(created.token, password="secret123") as chunks:
        assert b"".join(chunks) == b"protected"
    info = client.head_share(created.token, password="secret123")
    assert info.content_length is None or info.content_length == 9
    manifest = client.get_share_p2p_manifest(created.token, password="secret123")
    assert manifest.chunk_count == 3
    _ = seen


def test_login_session_management(make_client: Any) -> None:
    session_id = "88888888-8888-4888-8888-888888888888"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/me/sessions" and request.method == "GET":
            return json_response(
                request,
                payload={
                    "items": [
                        {
                            "id": session_id,
                            "created_at": NOW,
                            "expires_at": NOW,
                            "last_seen_at": NOW,
                            "user_agent": "pytest",
                            "remote_addr": "127.0.0.1",
                            "current": True,
                        }
                    ]
                },
            )
        if request.url.path == "/api/v1/me/sessions" and request.method == "DELETE":
            return json_response(request, payload={"revoked": 2})
        if request.url.path == f"/api/v1/me/sessions/{session_id}":
            return httpx.Response(204, request=request)
        return json_response(request, status=404)

    client = make_client(handler)
    sessions = client.list_sessions()
    assert len(sessions) == 1
    assert sessions[0].current is True
    assert sessions[0].user_agent == "pytest"
    client.revoke_session(session_id)
    assert client.revoke_other_sessions() == 2
