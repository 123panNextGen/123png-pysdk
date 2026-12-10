"""Synchronous client for the 123png-server HTTP API."""

from __future__ import annotations

from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from time import sleep
from typing import Any, cast
from urllib.parse import quote
from uuid import UUID

import httpx

from ._common import (
    ProgressCallback,
    Source,
    auth_headers,
    clean_json,
    clean_params,
    content_info_headers,
    guess_content_type,
    iter_chunks,
    normalize_base_url,
    open_source,
    source_size,
)
from .errors import NotModifiedError, raise_for_response
from .models import (
    APIKey,
    APIKeyCreateResult,
    AuthResult,
    BatchDeleteResult,
    BatchRestoreResult,
    BlobProbe,
    ContentInfo,
    File,
    Health,
    LoginSession,
    P2PDownloadResult,
    P2PManifest,
    P2PPeer,
    P2PPeerRegistration,
    Page,
    Share,
    ShareCreateResult,
    UploadPart,
    UploadSession,
    User,
    Whoami,
)


def _dict(response: httpx.Response) -> dict[str, Any]:
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("expected a JSON object response")
    return cast(dict[str, Any], payload)


def _items(payload: Mapping[str, Any], converter: Any) -> list[Any]:
    raw = payload.get("items")
    if not isinstance(raw, list):
        return []
    return [converter(item) for item in raw if isinstance(item, dict)]


_IDEMPOTENT = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


def _can_retry_content(content: Any) -> bool:
    return content is None or isinstance(content, (bytes, str, bytearray, memoryview))


class Client:
    """Synchronous 123png API client.

    ``token`` can be an API key (``pnk_...``) or a login session token
    (``ses_...``). Login/register calls update the token automatically.
    The client is a context manager and must be closed when no longer needed.
    """

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        auth_style: str = "bearer",
        timeout: float | httpx.Timeout = 30.0,
        headers: Mapping[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        follow_redirects: bool = False,
        trust_env: bool = True,
        auto_auth: bool = True,
        max_retries: int = 0,
        retry_backoff: float = 0.25,
        retry_statuses: frozenset[int] = _RETRYABLE_STATUS,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.token = token
        self.auth_style = auth_style
        self.auto_auth = auto_auth
        self.trust_env = trust_env
        if max_retries < 0 or retry_backoff < 0:
            raise ValueError("max_retries and retry_backoff must not be negative")
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.retry_statuses = retry_statuses
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            headers=dict(headers or {}),
            transport=transport,
            follow_redirects=follow_redirects,
            trust_env=trust_env,
        )

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"Client(base_url={self.base_url!r}, auth={'set' if self.token else 'none'})"

    def close(self) -> None:
        self._http.close()

    def set_token(self, token: str | None, *, auth_style: str | None = None) -> None:
        self.token = token
        if auth_style is not None:
            self.auth_style = auth_style

    def _request(
        self, method: str, path: str, *, check: bool = True, **kwargs: Any
    ) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.update(auth_headers(self.token, self.auth_style))
        content = kwargs.get("content")
        can_retry = method.upper() in _IDEMPOTENT and _can_retry_content(content)
        attempt = 0
        while True:
            response = self._http.request(method, path, headers=headers, **kwargs)
            if (
                not can_retry
                or response.status_code not in self.retry_statuses
                or attempt >= self.max_retries
            ):
                break
            delay = self.retry_backoff * (2**attempt)
            retry_after = response.headers.get("Retry-After")
            if retry_after is not None:
                with suppress(ValueError):
                    delay = min(float(retry_after), 5.0)
            sleep(delay)
            attempt += 1
        if check:
            raise_for_response(response)
        return response

    # --- system / account -------------------------------------------------

    def health(self) -> Health:
        return Health.from_dict(_dict(self._request("GET", "healthz")))

    def ready(self) -> bool:
        response = self._request("GET", "readyz", check=False)
        if response.status_code == 503:
            return False
        raise_for_response(response)
        return True

    def metrics(self) -> str:
        response = self._request("GET", "metrics")
        raise_for_response(response)
        return response.text

    def whoami(self) -> Whoami:
        return Whoami.from_dict(_dict(self._request("GET", "api/v1/whoami")))

    def register(self, username: str, password: str, *, email: str | None = None) -> AuthResult:
        response = self._request(
            "POST",
            "api/v1/auth/register",
            json=clean_json(username=username, password=password, email=email),
        )
        raise_for_response(response)
        result = AuthResult.from_dict(_dict(response))
        if self.auto_auth:
            self.set_token(result.session.token)
        return result

    def login(self, login: str, password: str) -> AuthResult:
        response = self._request(
            "POST", "api/v1/auth/login", json={"login": login, "password": password}
        )
        raise_for_response(response)
        result = AuthResult.from_dict(_dict(response))
        if self.auto_auth:
            self.set_token(result.session.token)
        return result

    def logout(self) -> None:
        response = self._request("POST", "api/v1/auth/logout")
        raise_for_response(response)
        self.token = None

    def get_me(self) -> User:
        return User.from_dict(_dict(self._request("GET", "api/v1/me")))

    # --- API keys ---------------------------------------------------------

    def list_api_keys(self) -> list[APIKey]:
        payload = _dict(self._request("GET", "api/v1/me/api-keys"))
        return cast(list[APIKey], _items(payload, APIKey.from_dict))

    def create_api_key(
        self,
        name: str,
        *,
        scopes: list[str] | None = None,
        expires_in_seconds: int | None = None,
    ) -> APIKeyCreateResult:
        response = self._request(
            "POST",
            "api/v1/me/api-keys",
            json=clean_json(name=name, scopes=scopes, expires_in_seconds=expires_in_seconds),
        )
        raise_for_response(response)
        return APIKeyCreateResult.from_dict(_dict(response))

    def rotate_api_key(
        self, key_id: UUID | str, *, expires_in_seconds: int | None = None
    ) -> APIKeyCreateResult:
        body: dict[str, Any] = {}
        if expires_in_seconds is not None:
            body["expires_in_seconds"] = expires_in_seconds
        response = self._request("POST", f"api/v1/me/api-keys/{key_id}/rotate", json=body)
        raise_for_response(response)
        return APIKeyCreateResult.from_dict(_dict(response))

    def revoke_api_key(self, key_id: UUID | str) -> None:
        raise_for_response(self._request("DELETE", f"api/v1/me/api-keys/{key_id}"))

    # --- login sessions ---------------------------------------------------

    def list_sessions(self, *, limit: int = 100) -> list[LoginSession]:
        payload = _dict(self._request("GET", "api/v1/me/sessions", params={"limit": limit}))
        return cast(list[LoginSession], _items(payload, LoginSession.from_dict))

    def revoke_session(self, session_id: UUID | str) -> None:
        raise_for_response(self._request("DELETE", f"api/v1/me/sessions/{session_id}"))

    def revoke_other_sessions(self) -> int:
        payload = _dict(self._request("DELETE", "api/v1/me/sessions"))
        value = payload.get("revoked")
        return value if isinstance(value, int) else 0

    # --- admin ------------------------------------------------------------

    def list_users(self, *, limit: int = 100) -> list[User]:
        payload = _dict(self._request("GET", "api/v1/admin/users", params={"limit": limit}))
        return cast(list[User], _items(payload, User.from_dict))

    def update_user(
        self,
        user_id: UUID | str,
        *,
        status: str | None = None,
        is_admin: bool | None = None,
    ) -> User:
        response = self._request(
            "PATCH",
            f"api/v1/admin/users/{user_id}",
            json=clean_json(status=status, is_admin=is_admin),
        )
        raise_for_response(response)
        return User.from_dict(_dict(response))

    # --- p2p --------------------------------------------------------------

    def register_peer(
        self,
        name: str,
        endpoint: str,
        public_key: str,
        cached_hashes: list[str],
    ) -> P2PPeerRegistration:
        """Register this device as a cached-content peer."""
        response = self._request(
            "POST",
            "api/v1/p2p/peers",
            json={
                "name": name,
                "endpoint": endpoint,
                "public_key": public_key,
                "cached_hashes": cached_hashes,
            },
        )
        raise_for_response(response)
        return P2PPeerRegistration.from_dict(_dict(response))

    def update_peer(
        self,
        peer_id: UUID | str,
        name: str,
        endpoint: str,
        public_key: str,
        cached_hashes: list[str],
    ) -> P2PPeerRegistration:
        """Refresh a peer advertisement (heartbeat)."""
        response = self._request(
            "PUT",
            f"api/v1/p2p/peers/{peer_id}",
            json={
                "name": name,
                "endpoint": endpoint,
                "public_key": public_key,
                "cached_hashes": cached_hashes,
            },
        )
        raise_for_response(response)
        return P2PPeerRegistration.from_dict(_dict(response))

    def list_peers(self, *, limit: int = 100) -> list[P2PPeer]:
        payload = _dict(self._request("GET", "api/v1/p2p/peers", params={"limit": limit}))
        return cast(list[P2PPeer], _items(payload, P2PPeer.from_dict))

    def delete_peer(self, peer_id: UUID | str) -> None:
        raise_for_response(self._request("DELETE", f"api/v1/p2p/peers/{peer_id}"))

    def get_p2p_manifest(self, file_id: UUID | str) -> P2PManifest:
        response = self._request("GET", f"api/v1/files/{file_id}/p2p")
        raise_for_response(response)
        return P2PManifest.from_dict(_dict(response))

    def get_share_p2p_manifest(self, token: str, *, password: str | None = None) -> P2PManifest:
        headers = {"X-Share-Password": password} if password is not None else None
        response = self._request(
            "GET", f"api/v1/shares/{quote(token, safe='')}/p2p", headers=headers
        )
        raise_for_response(response)
        return P2PManifest.from_dict(_dict(response))

    def p2p_download(
        self,
        file_id: UUID | str,
        destination: str | Path,
        *,
        allow_private_peers: bool = False,
        max_parallel: int = 4,
        chunk_retries: int = 1,
        fallback: bool = True,
        progress: ProgressCallback | None = None,
        peer: Any | None = None,
    ) -> P2PDownloadResult:
        """Download a file using direct peer transfer with server fallback.

        Every chunk is verified against the manifest before it is written.
        Peer content is AES-GCM encrypted in transit. Private/loopback peer
        addresses are rejected unless ``allow_private_peers`` is true.
        """
        from .p2p import download_p2p

        return download_p2p(
            self,
            file_id,
            destination,
            share_token=None,
            share_password=None,
            allow_private_peers=allow_private_peers,
            max_parallel=max_parallel,
            chunk_retries=chunk_retries,
            fallback=fallback,
            progress=progress,
            peer=peer,
        )

    def p2p_download_share(
        self,
        token: str,
        destination: str | Path,
        *,
        allow_private_peers: bool = False,
        max_parallel: int = 4,
        chunk_retries: int = 1,
        fallback: bool = True,
        progress: ProgressCallback | None = None,
        peer: Any | None = None,
        password: str | None = None,
    ) -> P2PDownloadResult:
        """P2P-assisted public share download.

        The manifest consumes one share download when peers are available.
        If direct transfer fails and ``fallback`` is true, the normal share
        endpoint is used; this can consume a second download.
        """
        from .p2p import download_p2p

        return download_p2p(
            self,
            None,
            destination,
            share_token=token,
            share_password=password,
            allow_private_peers=allow_private_peers,
            max_parallel=max_parallel,
            chunk_retries=chunk_retries,
            fallback=fallback,
            progress=progress,
            peer=peer,
        )

    # --- files ------------------------------------------------------------

    def upload_file(
        self,
        name: str,
        source: Source,
        *,
        content_type: str | None = None,
        file_id: UUID | str | None = None,
    ) -> File:
        headers = {
            "X-File-Name": name,
            "Content-Type": guess_content_type(name, content_type),
        }
        if file_id is not None:
            headers["X-File-Id"] = str(file_id)
        if isinstance(source, (bytes, bytearray, memoryview)):
            response = self._request("POST", "api/v1/files", headers=headers, content=bytes(source))
        else:
            with open_source(source) as handle:
                response = self._request(
                    "POST", "api/v1/files", headers=headers, content=iter_chunks(handle)
                )
        raise_for_response(response)
        return File.from_dict(_dict(response))

    def get_file(self, file_id: UUID | str) -> File:
        return File.from_dict(_dict(self._request("GET", f"api/v1/files/{file_id}")))

    def list_files(
        self,
        *,
        state: str = "active",
        limit: int = 100,
        cursor: str | None = None,
    ) -> Page[File]:
        payload = _dict(
            self._request(
                "GET",
                "api/v1/files",
                params=clean_params(state=state, limit=limit, cursor=cursor),
            )
        )
        next_cursor = payload.get("next_cursor")
        return Page(
            items=cast(list[File], _items(payload, File.from_dict)),
            next_cursor=next_cursor if isinstance(next_cursor, str) and next_cursor else None,
        )

    def iter_files(self, *, state: str = "active", limit: int = 100) -> Iterator[File]:
        cursor: str | None = None
        while True:
            page = self.list_files(state=state, limit=limit, cursor=cursor)
            yield from page.items
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    def delete_file(self, file_id: UUID | str, *, purge: bool = False) -> None:
        response = self._request(
            "DELETE", f"api/v1/files/{file_id}", params={"purge": "true" if purge else "false"}
        )
        raise_for_response(response)

    def restore_file(self, file_id: UUID | str) -> File:
        response = self._request("POST", f"api/v1/files/{file_id}/restore")
        raise_for_response(response)
        return File.from_dict(_dict(response))

    def batch_delete(self, ids: list[UUID | str], *, purge: bool = False) -> BatchDeleteResult:
        response = self._request(
            "POST",
            "api/v1/files/batch-delete",
            json={"ids": [str(i) for i in ids], "purge": purge},
        )
        raise_for_response(response)
        return BatchDeleteResult.from_dict(_dict(response))

    def batch_restore(self, ids: list[UUID | str]) -> BatchRestoreResult:
        response = self._request(
            "POST", "api/v1/files/batch-restore", json={"ids": [str(i) for i in ids]}
        )
        raise_for_response(response)
        return BatchRestoreResult.from_dict(_dict(response))

    def instant_upload(
        self,
        file_hash: str,
        name: str,
        *,
        content_type: str | None = None,
        size: int | None = None,
        file_id: UUID | str | None = None,
    ) -> File:
        body = clean_json(
            hash=file_hash,
            name=name,
            content_type=content_type,
            size=size,
            file_id=str(file_id) if file_id is not None else None,
        )
        response = self._request("POST", "api/v1/files/instant", json=body)
        raise_for_response(response)
        return File.from_dict(_dict(response))

    def probe_blob(self, file_hash: str) -> BlobProbe | None:
        response = self._request("GET", f"api/v1/blobs/{file_hash}", check=False)
        if response.status_code == 404:
            return None
        raise_for_response(response)
        return BlobProbe.from_dict(_dict(response))

    def has_blob(self, file_hash: str) -> bool:
        response = self._request("HEAD", f"api/v1/blobs/{file_hash}", check=False)
        if response.status_code == 404:
            return False
        raise_for_response(response)
        return True

    # --- downloads --------------------------------------------------------

    @contextmanager
    def open_file(
        self,
        file_id: UUID | str,
        *,
        byte_range: str | None = None,
        if_none_match: str | None = None,
        if_range: str | None = None,
        chunk_size: int = 1 << 20,
    ) -> Generator[Iterator[bytes], None, None]:
        headers = clean_params(
            Range=byte_range, **{"If-None-Match": if_none_match, "If-Range": if_range}
        )
        with self._http.stream(
            "GET",
            f"api/v1/files/{file_id}/content",
            headers={**auth_headers(self.token, self.auth_style), **headers},
        ) as response:
            if response.status_code == 304:
                raise NotModifiedError(response)
            if not response.is_success:
                _ = response.read()
            raise_for_response(response)
            yield response.iter_bytes(chunk_size)

    def download_file(
        self,
        file_id: UUID | str,
        *,
        byte_range: str | None = None,
        if_none_match: str | None = None,
        if_range: str | None = None,
        chunk_size: int = 1 << 20,
    ) -> bytes | None:
        try:
            with self.open_file(
                file_id,
                byte_range=byte_range,
                if_none_match=if_none_match,
                if_range=if_range,
                chunk_size=chunk_size,
            ) as chunks:
                return b"".join(chunks)
        except NotModifiedError:
            return None

    def download_file_to(
        self,
        file_id: UUID | str,
        destination: str | Path,
        *,
        byte_range: str | None = None,
        chunk_size: int = 1 << 20,
    ) -> bool:
        try:
            with (
                self.open_file(file_id, byte_range=byte_range, chunk_size=chunk_size) as chunks,
                Path(destination).open("wb") as handle,
            ):
                for chunk in chunks:
                    _ = handle.write(chunk)
            return True
        except NotModifiedError:
            return False

    def head_file(
        self,
        file_id: UUID | str,
        *,
        byte_range: str | None = None,
        if_none_match: str | None = None,
        if_range: str | None = None,
    ) -> ContentInfo:
        headers = clean_params(
            Range=byte_range, **{"If-None-Match": if_none_match, "If-Range": if_range}
        )
        response = self._http.head(
            f"api/v1/files/{file_id}/content",
            headers={**auth_headers(self.token, self.auth_style), **headers},
        )
        if response.status_code == 304:
            return ContentInfo(status_code=304, not_modified=True)
        raise_for_response(response)
        etag, length, content_range, accept_ranges = content_info_headers(
            response.headers, response.status_code
        )
        return ContentInfo(
            status_code=response.status_code,
            etag=etag,
            content_length=length,
            content_range=content_range,
            accept_ranges=accept_ranges,
        )

    # --- shares -----------------------------------------------------------

    def create_share(
        self,
        file_id: UUID | str,
        *,
        expires_in_seconds: int | None = None,
        max_downloads: int = 0,
        password: str | None = None,
    ) -> ShareCreateResult:
        body = clean_json(
            expires_in_seconds=expires_in_seconds,
            max_downloads=max_downloads,
            password=password,
        )
        response = self._request("POST", f"api/v1/files/{file_id}/shares", json=body)
        raise_for_response(response)
        return ShareCreateResult.from_dict(_dict(response))

    def list_shares(self, *, file_id: UUID | str | None = None, limit: int = 100) -> list[Share]:
        payload = _dict(
            self._request(
                "GET",
                "api/v1/shares",
                params=clean_params(limit=limit, file_id=str(file_id) if file_id else None),
            )
        )
        return cast(list[Share], _items(payload, Share.from_dict))

    def revoke_share(self, share_id: UUID | str) -> None:
        raise_for_response(self._request("DELETE", f"api/v1/shares/{share_id}"))

    def _share_content_path(self, token: str) -> str:
        return f"api/v1/shares/{quote(token, safe='')}/content"

    @contextmanager
    def open_share(
        self,
        token: str,
        *,
        byte_range: str | None = None,
        if_none_match: str | None = None,
        if_range: str | None = None,
        chunk_size: int = 1 << 20,
        password: str | None = None,
    ) -> Generator[Iterator[bytes], None, None]:
        headers = clean_params(
            Range=byte_range,
            **{
                "If-None-Match": if_none_match,
                "If-Range": if_range,
                "X-Share-Password": password,
            },
        )
        with self._http.stream("GET", self._share_content_path(token), headers=headers) as response:
            if response.status_code == 304:
                raise NotModifiedError(response)
            if not response.is_success:
                _ = response.read()
            raise_for_response(response)
            yield response.iter_bytes(chunk_size)

    def download_share(
        self,
        token: str,
        *,
        byte_range: str | None = None,
        if_none_match: str | None = None,
        if_range: str | None = None,
        chunk_size: int = 1 << 20,
        password: str | None = None,
    ) -> bytes | None:
        try:
            with self.open_share(
                token,
                byte_range=byte_range,
                if_none_match=if_none_match,
                if_range=if_range,
                chunk_size=chunk_size,
                password=password,
            ) as chunks:
                return b"".join(chunks)
        except NotModifiedError:
            return None

    def download_share_to(
        self,
        token: str,
        destination: str | Path,
        *,
        byte_range: str | None = None,
        chunk_size: int = 1 << 20,
        password: str | None = None,
    ) -> bool:
        try:
            with (
                self.open_share(
                    token, byte_range=byte_range, chunk_size=chunk_size, password=password
                ) as chunks,
                Path(destination).open("wb") as handle,
            ):
                for chunk in chunks:
                    _ = handle.write(chunk)
            return True
        except NotModifiedError:
            return False

    def head_share(
        self,
        token: str,
        *,
        byte_range: str | None = None,
        if_none_match: str | None = None,
        password: str | None = None,
    ) -> ContentInfo:
        headers = clean_params(
            Range=byte_range, **{"If-None-Match": if_none_match, "X-Share-Password": password}
        )
        response = self._http.head(self._share_content_path(token), headers=headers)
        if response.status_code == 304:
            return ContentInfo(status_code=304, not_modified=True)
        raise_for_response(response)
        etag, length, content_range, accept_ranges = content_info_headers(
            response.headers, response.status_code
        )
        return ContentInfo(
            status_code=response.status_code,
            etag=etag,
            content_length=length,
            content_range=content_range,
            accept_ranges=accept_ranges,
        )

    # --- multipart uploads ------------------------------------------------

    def create_upload(
        self,
        name: str,
        size: int,
        *,
        content_type: str | None = None,
        expected_hash: str | None = None,
        part_size: int | None = None,
    ) -> UploadSession:
        body = clean_json(
            name=name,
            size=size,
            content_type=guess_content_type(name, content_type),
            hash=expected_hash,
            part_size=part_size,
        )
        response = self._request("POST", "api/v1/uploads", json=body)
        raise_for_response(response)
        return UploadSession.from_dict(_dict(response))

    def list_uploads(self, *, limit: int = 100) -> list[UploadSession]:
        payload = _dict(self._request("GET", "api/v1/uploads", params={"limit": limit}))
        return cast(list[UploadSession], _items(payload, UploadSession.from_dict))

    def get_upload(self, upload_id: UUID | str) -> UploadSession:
        response = self._request("GET", f"api/v1/uploads/{upload_id}")
        raise_for_response(response)
        return UploadSession.from_dict(_dict(response))

    def upload_part(self, upload_id: UUID | str, part_number: int, data: bytes) -> UploadPart:
        response = self._request(
            "PUT",
            f"api/v1/uploads/{upload_id}/parts/{part_number}",
            headers={"Content-Type": "application/octet-stream"},
            content=data,
        )
        raise_for_response(response)
        return UploadPart.from_dict(_dict(response))

    def complete_upload(self, upload_id: UUID | str, *, expected_hash: str | None = None) -> File:
        body = clean_json(hash=expected_hash)
        response = self._request("POST", f"api/v1/uploads/{upload_id}/complete", json=body)
        raise_for_response(response)
        return File.from_dict(_dict(response))

    def abort_upload(self, upload_id: UUID | str) -> None:
        raise_for_response(self._request("DELETE", f"api/v1/uploads/{upload_id}"))

    def upload_multipart(
        self,
        name: str,
        source: Source,
        *,
        content_type: str | None = None,
        part_size: int | None = None,
        expected_hash: str | None = None,
        upload_id: UUID | str | None = None,
        progress: ProgressCallback | None = None,
    ) -> File:
        """Upload a seekable source in parts, resuming an existing session.

        ``progress`` is called as ``progress(uploaded_bytes, total_bytes)``.
        Existing parts are skipped, so passing ``upload_id`` resumes an
        interrupted upload. The source must be seekable.
        """
        total = source_size(source)
        if upload_id is None:
            session = self.create_upload(
                name,
                total,
                content_type=content_type,
                expected_hash=expected_hash,
                part_size=part_size,
            )
        else:
            session = self.get_upload(upload_id)
            if session.size != total:
                raise ValueError(f"source size {total} does not match session size {session.size}")
        existing = {part.part_number for part in session.parts}
        uploaded = sum(part.size for part in session.parts if part.part_number in existing)
        if progress is not None:
            progress(uploaded, total)
        with open_source(source) as handle:
            base = handle.tell() if hasattr(handle, "tell") else 0
            for number in range(1, session.parts_total + 1):
                if number in existing:
                    continue
                offset = (number - 1) * session.part_size
                length = min(session.part_size, total - offset)
                _ = handle.seek(base + offset)
                data = handle.read(length)
                if len(data) != length:
                    raise OSError(f"short read for part {number}: {len(data)} != {length}")
                _ = self.upload_part(session.id, number, data)
                uploaded += length
                if progress is not None:
                    progress(uploaded, total)
        return self.complete_upload(session.id, expected_hash=expected_hash)
