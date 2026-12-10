"""Typed response models for the 123png-server API.

Models are plain immutable dataclasses so they are cheap to construct and do
not pull in a validation runtime. Server timestamps are parsed into
timezone-aware :class:`datetime.datetime` values when possible.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Generic, TypeVar, cast
from uuid import UUID

T = TypeVar("T")


def _dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    raw = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed


def _uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            return None
    return None


def _required_uuid(value: object) -> UUID:
    parsed = _uuid(value)
    if parsed is None:
        raise ValueError(f"invalid UUID: {value!r}")
    return parsed


def _str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _bool(value: object, default: bool = False) -> bool:
    return value if isinstance(value, bool) else default


def _int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _mapping(value: object) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], value) if isinstance(value, dict) else {}


@dataclass(frozen=True, slots=True)
class File:
    id: UUID
    name: str
    content_type: str
    size: int
    hash: str
    etag: str
    created_at: datetime | None
    deleted_at: datetime | None = None
    deduplicated: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> File:
        return cls(
            id=_required_uuid(data.get("id")),
            name=_str(data.get("name")),
            content_type=_str(data.get("content_type")),
            size=_int(data.get("size")),
            hash=_str(data.get("hash")),
            etag=_str(data.get("etag")),
            created_at=_dt(data.get("created_at")),
            deleted_at=_dt(data.get("deleted_at")),
            deduplicated=_bool(data.get("deduplicated")),
        )


@dataclass(frozen=True, slots=True)
class Page(Generic[T]):
    items: list[T]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class UploadPart:
    part_number: int
    size: int
    hash: str
    etag: str
    created_at: datetime | None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UploadPart:
        return cls(
            part_number=_int(data.get("part_number")),
            size=_int(data.get("size")),
            hash=_str(data.get("hash")),
            etag=_str(data.get("etag")),
            created_at=_dt(data.get("created_at")),
        )


@dataclass(frozen=True, slots=True)
class UploadSession:
    id: UUID
    name: str
    content_type: str
    size: int
    part_size: int
    parts_total: int
    status: str
    created_at: datetime | None
    expires_at: datetime | None
    uploaded_bytes: int
    hash: str | None = None
    file_id: UUID | None = None
    completed_at: datetime | None = None
    parts: list[UploadPart] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UploadSession:
        raw_parts = data.get("parts")
        parts = (
            [UploadPart.from_dict(_mapping(p)) for p in raw_parts if isinstance(p, dict)]
            if isinstance(raw_parts, list)
            else []
        )
        return cls(
            id=_required_uuid(data.get("id")),
            name=_str(data.get("name")),
            content_type=_str(data.get("content_type")),
            size=_int(data.get("size")),
            part_size=_int(data.get("part_size")),
            parts_total=_int(data.get("parts_total")),
            status=_str(data.get("status")),
            created_at=_dt(data.get("created_at")),
            expires_at=_dt(data.get("expires_at")),
            uploaded_bytes=_int(data.get("uploaded_bytes")),
            hash=_str(data.get("hash")) or None,
            file_id=_uuid(data.get("file_id")),
            completed_at=_dt(data.get("completed_at")),
            parts=parts,
        )


@dataclass(frozen=True, slots=True)
class Share:
    id: UUID
    file_id: UUID
    token_prefix: str
    max_downloads: int
    download_count: int
    created_at: datetime | None
    active: bool
    password_protected: bool = False
    expires_at: datetime | None = None
    revoked_at: datetime | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Share:
        return cls(
            id=_required_uuid(data.get("id")),
            file_id=_required_uuid(data.get("file_id")),
            token_prefix=_str(data.get("token_prefix")),
            max_downloads=_int(data.get("max_downloads")),
            download_count=_int(data.get("download_count")),
            created_at=_dt(data.get("created_at")),
            active=_bool(data.get("active")),
            password_protected=_bool(data.get("password_protected")),
            expires_at=_dt(data.get("expires_at")),
            revoked_at=_dt(data.get("revoked_at")),
        )


@dataclass(frozen=True, slots=True)
class ShareCreateResult:
    share: Share
    token: str
    url: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShareCreateResult:
        return cls(
            share=Share.from_dict(_mapping(data.get("share"))),
            token=_str(data.get("token")),
            url=_str(data.get("url")),
        )


@dataclass(frozen=True, slots=True)
class User:
    id: UUID
    username: str
    is_admin: bool
    status: str
    created_at: datetime | None
    updated_at: datetime | None
    email: str | None = None
    last_login_at: datetime | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> User:
        return cls(
            id=_required_uuid(data.get("id")),
            username=_str(data.get("username")),
            is_admin=_bool(data.get("is_admin")),
            status=_str(data.get("status")),
            created_at=_dt(data.get("created_at")),
            updated_at=_dt(data.get("updated_at")),
            email=_str(data.get("email")) or None,
            last_login_at=_dt(data.get("last_login_at")),
        )


@dataclass(frozen=True, slots=True)
class Session:
    token: str
    session_id: UUID
    expires_at: datetime | None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Session:
        return cls(
            token=_str(data.get("token")),
            session_id=_required_uuid(data.get("session_id")),
            expires_at=_dt(data.get("expires_at")),
        )


@dataclass(frozen=True, slots=True)
class AuthResult:
    user: User
    session: Session

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AuthResult:
        return cls(
            user=User.from_dict(_mapping(data.get("user"))),
            session=Session.from_dict(_mapping(data.get("session"))),
        )


@dataclass(frozen=True, slots=True)
class APIKey:
    id: UUID
    user_id: UUID
    name: str
    key_prefix: str
    scopes: list[str]
    created_at: datetime | None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> APIKey:
        raw_scopes = data.get("scopes")
        scopes = (
            [s for s in raw_scopes if isinstance(s, str)] if isinstance(raw_scopes, list) else []
        )
        return cls(
            id=_required_uuid(data.get("id")),
            user_id=_required_uuid(data.get("user_id")),
            name=_str(data.get("name")),
            key_prefix=_str(data.get("key_prefix")),
            scopes=scopes,
            created_at=_dt(data.get("created_at")),
            expires_at=_dt(data.get("expires_at")),
            revoked_at=_dt(data.get("revoked_at")),
        )


@dataclass(frozen=True, slots=True)
class APIKeyCreateResult:
    key: APIKey
    token: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> APIKeyCreateResult:
        return cls(key=APIKey.from_dict(_mapping(data.get("key"))), token=_str(data.get("token")))


@dataclass(frozen=True, slots=True)
class Whoami:
    user_id: UUID
    username: str
    is_admin: bool
    auth_method: str
    scopes: list[str]
    key_id: UUID | None = None
    session_id: UUID | None = None
    name: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Whoami:
        raw_scopes = data.get("scopes")
        scopes = (
            [s for s in raw_scopes if isinstance(s, str)] if isinstance(raw_scopes, list) else []
        )
        return cls(
            user_id=_required_uuid(data.get("user_id")),
            username=_str(data.get("username")),
            is_admin=_bool(data.get("is_admin")),
            auth_method=_str(data.get("auth_method")),
            scopes=scopes,
            key_id=_uuid(data.get("key_id")),
            session_id=_uuid(data.get("session_id")),
            name=_str(data.get("name")),
        )


@dataclass(frozen=True, slots=True)
class Health:
    status: str
    version: str = ""
    commit: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Health:
        return cls(
            status=_str(data.get("status")),
            version=_str(data.get("version")),
            commit=_str(data.get("commit")),
        )


@dataclass(frozen=True, slots=True)
class BlobProbe:
    exists: bool
    hash: str
    size: int

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BlobProbe:
        return cls(
            exists=_bool(data.get("exists")),
            hash=_str(data.get("hash")),
            size=_int(data.get("size")),
        )


@dataclass(frozen=True, slots=True)
class BatchDeleteResult:
    deleted: list[UUID]
    errors: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchDeleteResult:
        raw = data.get("deleted")
        deleted = (
            [u for item in raw if (u := _uuid(item)) is not None] if isinstance(raw, list) else []
        )
        raw_errors = data.get("errors")
        errors = (
            {str(k): str(v) for k, v in raw_errors.items() if isinstance(v, str)}
            if isinstance(raw_errors, dict)
            else {}
        )
        return cls(deleted=deleted, errors=errors)


@dataclass(frozen=True, slots=True)
class BatchRestoreResult:
    restored: list[UUID]
    errors: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchRestoreResult:
        raw = data.get("restored")
        restored = (
            [u for item in raw if (u := _uuid(item)) is not None] if isinstance(raw, list) else []
        )
        raw_errors = data.get("errors")
        errors = (
            {str(k): str(v) for k, v in raw_errors.items() if isinstance(v, str)}
            if isinstance(raw_errors, dict)
            else {}
        )
        return cls(restored=restored, errors=errors)


@dataclass(frozen=True, slots=True)
class ContentInfo:
    """Headers returned by a HEAD content request."""

    status_code: int
    etag: str | None = None
    content_length: int | None = None
    content_range: str | None = None
    accept_ranges: str | None = None
    not_modified: bool = False


@dataclass(frozen=True, slots=True)
class P2PPeer:
    """A device advertising cached content to the swarm."""

    id: UUID
    name: str
    endpoint: str
    public_key: str
    created_at: datetime | None
    last_seen_at: datetime | None
    expires_at: datetime | None
    cached_count: int = 0

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> P2PPeer:
        return cls(
            id=_required_uuid(data.get("id")),
            name=_str(data.get("name")),
            endpoint=_str(data.get("endpoint")),
            public_key=_str(data.get("public_key")),
            created_at=_dt(data.get("created_at")),
            last_seen_at=_dt(data.get("last_seen_at")),
            expires_at=_dt(data.get("expires_at")),
            cached_count=_int(data.get("cached_count")),
        )


@dataclass(frozen=True, slots=True)
class P2PPeerRegistration:
    peer: P2PPeer
    server_public_key: str
    server_key_id: str

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> P2PPeerRegistration:
        return cls(
            peer=P2PPeer.from_dict(_mapping(data.get("peer"))),
            server_public_key=_str(data.get("server_public_key")),
            server_key_id=_str(data.get("server_key_id")),
        )


@dataclass(frozen=True, slots=True)
class P2PPeerRoute:
    peer_id: UUID
    name: str
    endpoint: str
    ticket: str
    key: str
    expires_at: datetime | None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> P2PPeerRoute:
        return cls(
            peer_id=_required_uuid(data.get("peer_id")),
            name=_str(data.get("name")),
            endpoint=_str(data.get("endpoint")),
            ticket=_str(data.get("ticket")),
            key=_str(data.get("key")),
            expires_at=_dt(data.get("expires_at")),
        )


@dataclass(frozen=True, slots=True)
class P2PManifest:
    """Server-authoritative chunk map plus short-lived peer routes."""

    file_id: UUID
    hash: str
    size: int
    chunk_size: int
    chunk_count: int
    chunk_hashes: list[str]
    manifest_etag: str
    peers: list[P2PPeerRoute]
    expires_at: datetime | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> P2PManifest:
        raw_hashes = data.get("chunk_hashes")
        hashes = (
            [h for h in raw_hashes if isinstance(h, str)] if isinstance(raw_hashes, list) else []
        )
        raw_peers = data.get("peers")
        peers = (
            [P2PPeerRoute.from_dict(_mapping(p)) for p in raw_peers if isinstance(p, dict)]
            if isinstance(raw_peers, list)
            else []
        )
        return cls(
            file_id=_required_uuid(data.get("file_id")),
            hash=_str(data.get("hash")),
            size=_int(data.get("size")),
            chunk_size=_int(data.get("chunk_size")),
            chunk_count=_int(data.get("chunk_count")),
            chunk_hashes=hashes,
            manifest_etag=_str(data.get("manifest_etag")),
            peers=peers,
            expires_at=_dt(data.get("expires_at")),
        )


@dataclass(frozen=True, slots=True)
class P2PDownloadResult:
    """Outcome of a P2P-assisted download."""

    destination: str
    size: int
    bytes_from_peers: int
    bytes_from_server: int
    chunks_from_peers: int
    chunks_from_server: int
    peers_used: int
    resumed_chunks: int = 0


@dataclass(frozen=True, slots=True)
class LoginSession:
    """An active login session visible to its owner."""

    id: UUID
    created_at: datetime | None
    expires_at: datetime | None
    last_seen_at: datetime | None
    user_agent: str
    remote_addr: str
    current: bool

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LoginSession:
        return cls(
            id=_required_uuid(data.get("id")),
            created_at=_dt(data.get("created_at")),
            expires_at=_dt(data.get("expires_at")),
            last_seen_at=_dt(data.get("last_seen_at")),
            user_agent=_str(data.get("user_agent")),
            remote_addr=_str(data.get("remote_addr")),
            current=_bool(data.get("current")),
        )
