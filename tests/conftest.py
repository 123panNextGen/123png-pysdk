from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest

from png123 import Client

FILE_ID = UUID("11111111-1111-4111-8111-111111111111")
USER_ID = UUID("22222222-2222-4222-8222-222222222222")
SESSION_ID = UUID("33333333-3333-4333-8333-333333333333")
KEY_ID = UUID("44444444-4444-4444-8444-444444444444")
SHARE_ID = UUID("55555555-5555-4555-8555-555555555555")
UPLOAD_ID = UUID("66666666-6666-4666-8666-666666666666")
NOW = "2026-01-02T03:04:05Z"


def file_payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": str(FILE_ID),
        "name": "hello.txt",
        "content_type": "text/plain",
        "size": 5,
        "hash": "a" * 64,
        "etag": '"' + "a" * 64 + '"',
        "created_at": NOW,
        "deleted_at": None,
    }
    data.update(overrides)
    return data


def user_payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": str(USER_ID),
        "username": "alice",
        "email": "alice@example.com",
        "is_admin": False,
        "status": "active",
        "created_at": NOW,
        "updated_at": NOW,
        "last_login_at": None,
    }
    data.update(overrides)
    return data


def auth_payload(token: str = "ses_test_token") -> dict[str, Any]:
    return {
        "user": user_payload(),
        "session": {"token": token, "session_id": str(SESSION_ID), "expires_at": NOW},
    }


def api_key_payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": str(KEY_ID),
        "user_id": str(USER_ID),
        "name": "ci",
        "key_prefix": "pnk_abcd",
        "scopes": ["read", "write"],
        "created_at": NOW,
        "expires_at": NOW,
        "revoked_at": None,
    }
    data.update(overrides)
    return data


def upload_payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": str(UPLOAD_ID),
        "name": "big.bin",
        "content_type": "application/octet-stream",
        "size": 6,
        "part_size": 2,
        "parts_total": 3,
        "status": "active",
        "created_at": NOW,
        "expires_at": NOW,
        "uploaded_bytes": 0,
    }
    data.update(overrides)
    return data


def json_response(
    request: httpx.Request,
    status: int = 200,
    payload: Any | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    if payload is None:
        return httpx.Response(status, request=request, headers=headers)
    return httpx.Response(status, content=json.dumps(payload), request=request, headers=headers)


@pytest.fixture
def make_client() -> Iterator[Callable[..., Client]]:
    clients: list[Client] = []

    def factory(handler: Callable[[httpx.Request], httpx.Response], **kwargs: Any) -> Client:
        client = Client(
            "https://api.test",
            token=kwargs.pop("token", "pnk_test"),
            transport=httpx.MockTransport(handler),
            **kwargs,
        )
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.close()


@pytest.fixture
def utc_now() -> datetime:
    return datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
