"""Asynchronous client for the 123png-server HTTP API."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO, cast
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
from .errors import APIError, NotModifiedError, raise_for_response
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


class AsyncClient:
    """Asynchronous 123png API client.

    Usage::

        async with AsyncClient("http://127.0.0.1:8080", token=token) as client:
            files = await client.list_files()

    Login/register update the token automatically when ``auto_auth`` is true.
    """

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        auth_style: str = "bearer",
        timeout: float | httpx.Timeout = 30.0,
        headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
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
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            headers=dict(headers or {}),
            transport=transport,
            follow_redirects=follow_redirects,
            trust_env=trust_env,
        )

    async def __aenter__(self) -> AsyncClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        return f"AsyncClient(base_url={self.base_url!r}, auth={'set' if self.token else 'none'})"

    async def aclose(self) -> None:
        await self._http.aclose()

    def set_token(self, token: str | None, *, auth_style: str | None = None) -> None:
        self.token = token
        if auth_style is not None:
            self.auth_style = auth_style

    async def _request(
        self, method: str, path: str, *, check: bool = True, **kwargs: Any
    ) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.update(auth_headers(self.token, self.auth_style))
        content = kwargs.get("content")
        can_retry = method.upper() in _IDEMPOTENT and _can_retry_content(content)
        attempt = 0
        while True:
            response = await self._http.request(method, path, headers=headers, **kwargs)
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
            await asyncio.sleep(delay)
            attempt += 1
        if check:
            raise_for_response(response)
        return response

    # --- system / account -------------------------------------------------

    async def health(self) -> Health:
        return Health.from_dict(_dict(await self._request("GET", "healthz")))

    async def ready(self) -> bool:
        response = await self._request("GET", "readyz", check=False)
        if response.status_code == 503:
            return False
        raise_for_response(response)
        return True

    async def metrics(self) -> str:
        response = await self._request("GET", "metrics")
        raise_for_response(response)
        return response.text

    async def whoami(self) -> Whoami:
        return Whoami.from_dict(_dict(await self._request("GET", "api/v1/whoami")))

    async def register(
        self, username: str, password: str, *, email: str | None = None
    ) -> AuthResult:
        response = await self._request(
            "POST",
            "api/v1/auth/register",
            json=clean_json(username=username, password=password, email=email),
        )
        raise_for_response(response)
        result = AuthResult.from_dict(_dict(response))
        if self.auto_auth:
            self.set_token(result.session.token)
        return result

    async def login(self, login: str, password: str) -> AuthResult:
        response = await self._request(
            "POST", "api/v1/auth/login", json={"login": login, "password": password}
        )
        raise_for_response(response)
        result = AuthResult.from_dict(_dict(response))
        if self.auto_auth:
            self.set_token(result.session.token)
        return result

    async def logout(self) -> None:
        raise_for_response(await self._request("POST", "api/v1/auth/logout"))
        self.token = None

    async def get_me(self) -> User:
        return User.from_dict(_dict(await self._request("GET", "api/v1/me")))

    # --- API keys ---------------------------------------------------------

    async def list_api_keys(self) -> list[APIKey]:
        payload = _dict(await self._request("GET", "api/v1/me/api-keys"))
        return cast(list[APIKey], _items(payload, APIKey.from_dict))

    async def create_api_key(
        self,
        name: str,
        *,
        scopes: list[str] | None = None,
        expires_in_seconds: int | None = None,
    ) -> APIKeyCreateResult:
        response = await self._request(
            "POST",
            "api/v1/me/api-keys",
            json=clean_json(name=name, scopes=scopes, expires_in_seconds=expires_in_seconds),
        )
        raise_for_response(response)
        return APIKeyCreateResult.from_dict(_dict(response))

    async def rotate_api_key(
        self, key_id: UUID | str, *, expires_in_seconds: int | None = None
    ) -> APIKeyCreateResult:
        body: dict[str, Any] = {}
        if expires_in_seconds is not None:
            body["expires_in_seconds"] = expires_in_seconds
        response = await self._request("POST", f"api/v1/me/api-keys/{key_id}/rotate", json=body)
        raise_for_response(response)
        return APIKeyCreateResult.from_dict(_dict(response))

    async def revoke_api_key(self, key_id: UUID | str) -> None:
        raise_for_response(await self._request("DELETE", f"api/v1/me/api-keys/{key_id}"))

    # --- login sessions ---------------------------------------------------

    async def list_sessions(self, *, limit: int = 100) -> list[LoginSession]:
        payload = _dict(await self._request("GET", "api/v1/me/sessions", params={"limit": limit}))
        return cast(list[LoginSession], _items(payload, LoginSession.from_dict))

    async def revoke_session(self, session_id: UUID | str) -> None:
        raise_for_response(await self._request("DELETE", f"api/v1/me/sessions/{session_id}"))

    async def revoke_other_sessions(self) -> int:
        payload = _dict(await self._request("DELETE", "api/v1/me/sessions"))
        value = payload.get("revoked")
        return value if isinstance(value, int) else 0

    # --- admin ------------------------------------------------------------

    async def list_users(self, *, limit: int = 100) -> list[User]:
        payload = _dict(await self._request("GET", "api/v1/admin/users", params={"limit": limit}))
        return cast(list[User], _items(payload, User.from_dict))

    async def update_user(
        self,
        user_id: UUID | str,
        *,
        status: str | None = None,
        is_admin: bool | None = None,
    ) -> User:
        response = await self._request(
            "PATCH",
            f"api/v1/admin/users/{user_id}",
            json=clean_json(status=status, is_admin=is_admin),
        )
        raise_for_response(response)
        return User.from_dict(_dict(response))

    # --- p2p --------------------------------------------------------------

    async def register_peer(
        self,
        name: str,
        endpoint: str,
        public_key: str,
        cached_hashes: list[str],
    ) -> P2PPeerRegistration:
        response = await self._request(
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

    async def update_peer(
        self,
        peer_id: UUID | str,
        name: str,
        endpoint: str,
        public_key: str,
        cached_hashes: list[str],
    ) -> P2PPeerRegistration:
        response = await self._request(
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

    async def list_peers(self, *, limit: int = 100) -> list[P2PPeer]:
        payload = _dict(await self._request("GET", "api/v1/p2p/peers", params={"limit": limit}))
        return cast(list[P2PPeer], _items(payload, P2PPeer.from_dict))

    async def delete_peer(self, peer_id: UUID | str) -> None:
        raise_for_response(await self._request("DELETE", f"api/v1/p2p/peers/{peer_id}"))

    async def get_p2p_manifest(self, file_id: UUID | str) -> P2PManifest:
        response = await self._request("GET", f"api/v1/files/{file_id}/p2p")
        raise_for_response(response)
        return P2PManifest.from_dict(_dict(response))

    async def get_share_p2p_manifest(
        self, token: str, *, password: str | None = None
    ) -> P2PManifest:
        headers = {"X-Share-Password": password} if password is not None else None
        response = await self._request(
            "GET", f"api/v1/shares/{quote(token, safe='')}/p2p", headers=headers
        )
        raise_for_response(response)
        return P2PManifest.from_dict(_dict(response))

    async def p2p_download(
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
        """P2P-assisted download.

        The chunk engine performs disk I/O and peer HTTP requests in a worker
        thread; use :meth:`p2p_download` from concurrent tasks as needed.
        """
        try:
            manifest = await self.get_p2p_manifest(file_id)
        except APIError as exc:
            if fallback and exc.code == "p2p_disabled":
                target = await asyncio.to_thread(lambda: Path(destination).expanduser())
                await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
                _ = await self.download_file_to(file_id, target)
                size = await asyncio.to_thread(lambda: target.stat().st_size)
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
        return await self._run_p2p(
            file_id,
            None,
            manifest,
            destination,
            share_password=None,
            allow_private_peers=allow_private_peers,
            max_parallel=max_parallel,
            chunk_retries=chunk_retries,
            fallback=fallback,
            progress=progress,
            peer=peer,
        )

    async def p2p_download_share(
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
        try:
            manifest = await self.get_share_p2p_manifest(token, password=password)
        except APIError as exc:
            if fallback and exc.code == "p2p_disabled":
                target = await asyncio.to_thread(lambda: Path(destination).expanduser())
                await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
                _ = await self.download_share_to(token, target, password=password)
                size = await asyncio.to_thread(lambda: target.stat().st_size)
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
        return await self._run_p2p(
            None,
            token,
            manifest,
            destination,
            share_password=password,
            allow_private_peers=allow_private_peers,
            max_parallel=max_parallel,
            chunk_retries=chunk_retries,
            fallback=fallback,
            progress=progress,
            peer=peer,
        )

    async def _run_p2p(
        self,
        file_id: UUID | str | None,
        share_token: str | None,
        manifest: P2PManifest,
        destination: str | Path,
        *,
        share_password: str | None,
        allow_private_peers: bool,
        max_parallel: int,
        chunk_retries: int,
        fallback: bool,
        progress: ProgressCallback | None,
        peer: Any | None,
    ) -> P2PDownloadResult:
        from .client import Client
        from .p2p import download_p2p_manifest

        token = self.token
        auth_style = self.auth_style
        trust_env = self.trust_env

        def run() -> P2PDownloadResult:
            sync = Client(
                self.base_url,
                token=token,
                auth_style=auth_style,
                trust_env=trust_env,
            )
            try:
                return download_p2p_manifest(
                    sync,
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
            finally:
                sync.close()

        return await asyncio.to_thread(run)

    # --- files ------------------------------------------------------------

    async def upload_file(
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
            response = await self._request(
                "POST", "api/v1/files", headers=headers, content=bytes(source)
            )
        else:
            with open_source(source) as handle:
                response = await self._request(
                    "POST", "api/v1/files", headers=headers, content=iter_chunks(handle)
                )
        raise_for_response(response)
        return File.from_dict(_dict(response))

    async def get_file(self, file_id: UUID | str) -> File:
        return File.from_dict(_dict(await self._request("GET", f"api/v1/files/{file_id}")))

    async def list_files(
        self,
        *,
        state: str = "active",
        limit: int = 100,
        cursor: str | None = None,
    ) -> Page[File]:
        payload = _dict(
            await self._request(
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

    async def iter_files(self, *, state: str = "active", limit: int = 100) -> AsyncIterator[File]:
        cursor: str | None = None
        while True:
            page = await self.list_files(state=state, limit=limit, cursor=cursor)
            for item in page.items:
                yield item
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    async def delete_file(self, file_id: UUID | str, *, purge: bool = False) -> None:
        response = await self._request(
            "DELETE", f"api/v1/files/{file_id}", params={"purge": "true" if purge else "false"}
        )
        raise_for_response(response)

    async def restore_file(self, file_id: UUID | str) -> File:
        response = await self._request("POST", f"api/v1/files/{file_id}/restore")
        raise_for_response(response)
        return File.from_dict(_dict(response))

    async def batch_delete(
        self, ids: list[UUID | str], *, purge: bool = False
    ) -> BatchDeleteResult:
        response = await self._request(
            "POST",
            "api/v1/files/batch-delete",
            json={"ids": [str(i) for i in ids], "purge": purge},
        )
        raise_for_response(response)
        return BatchDeleteResult.from_dict(_dict(response))

    async def batch_restore(self, ids: list[UUID | str]) -> BatchRestoreResult:
        response = await self._request(
            "POST", "api/v1/files/batch-restore", json={"ids": [str(i) for i in ids]}
        )
        raise_for_response(response)
        return BatchRestoreResult.from_dict(_dict(response))

    async def instant_upload(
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
        response = await self._request("POST", "api/v1/files/instant", json=body)
        raise_for_response(response)
        return File.from_dict(_dict(response))

    async def probe_blob(self, file_hash: str) -> BlobProbe | None:
        response = await self._request("GET", f"api/v1/blobs/{file_hash}", check=False)
        if response.status_code == 404:
            return None
        raise_for_response(response)
        return BlobProbe.from_dict(_dict(response))

    async def has_blob(self, file_hash: str) -> bool:
        response = await self._request("HEAD", f"api/v1/blobs/{file_hash}", check=False)
        if response.status_code == 404:
            return False
        raise_for_response(response)
        return True

    # --- downloads --------------------------------------------------------

    @asynccontextmanager
    async def open_file(
        self,
        file_id: UUID | str,
        *,
        byte_range: str | None = None,
        if_none_match: str | None = None,
        if_range: str | None = None,
        chunk_size: int = 1 << 20,
        password: str | None = None,
    ) -> AsyncGenerator[AsyncIterator[bytes], None]:
        headers = clean_params(
            Range=byte_range,
            **{
                "If-None-Match": if_none_match,
                "If-Range": if_range,
                "X-Share-Password": password,
            },
        )
        async with self._http.stream(
            "GET",
            f"api/v1/files/{file_id}/content",
            headers={**auth_headers(self.token, self.auth_style), **headers},
        ) as response:
            if response.status_code == 304:
                raise NotModifiedError(response)
            if not response.is_success:
                _ = await response.aread()
            raise_for_response(response)
            yield response.aiter_bytes(chunk_size)

    async def download_file(
        self,
        file_id: UUID | str,
        *,
        byte_range: str | None = None,
        if_none_match: str | None = None,
        if_range: str | None = None,
        chunk_size: int = 1 << 20,
    ) -> bytes | None:
        try:
            async with self.open_file(
                file_id,
                byte_range=byte_range,
                if_none_match=if_none_match,
                if_range=if_range,
                chunk_size=chunk_size,
            ) as chunks:
                return b"".join([chunk async for chunk in chunks])
        except NotModifiedError:
            return None

    async def download_file_to(
        self,
        file_id: UUID | str,
        destination: str | Path,
        *,
        byte_range: str | None = None,
        chunk_size: int = 1 << 20,
    ) -> bool:
        try:
            async with self.open_file(
                file_id, byte_range=byte_range, chunk_size=chunk_size
            ) as chunks:
                handle = cast(BinaryIO, await asyncio.to_thread(Path(destination).open, "wb"))
                try:
                    async for chunk in chunks:
                        _ = await asyncio.to_thread(handle.write, chunk)
                finally:
                    await asyncio.to_thread(handle.close)
            return True
        except NotModifiedError:
            return False

    async def head_file(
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
        response = await self._http.head(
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

    async def create_share(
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
        response = await self._request("POST", f"api/v1/files/{file_id}/shares", json=body)
        raise_for_response(response)
        return ShareCreateResult.from_dict(_dict(response))

    async def list_shares(
        self, *, file_id: UUID | str | None = None, limit: int = 100
    ) -> list[Share]:
        payload = _dict(
            await self._request(
                "GET",
                "api/v1/shares",
                params=clean_params(limit=limit, file_id=str(file_id) if file_id else None),
            )
        )
        return cast(list[Share], _items(payload, Share.from_dict))

    async def revoke_share(self, share_id: UUID | str) -> None:
        raise_for_response(await self._request("DELETE", f"api/v1/shares/{share_id}"))

    def _share_content_path(self, token: str) -> str:
        return f"api/v1/shares/{quote(token, safe='')}/content"

    @asynccontextmanager
    async def open_share(
        self,
        token: str,
        *,
        byte_range: str | None = None,
        if_none_match: str | None = None,
        if_range: str | None = None,
        chunk_size: int = 1 << 20,
        password: str | None = None,
    ) -> AsyncGenerator[AsyncIterator[bytes], None]:
        headers = clean_params(
            Range=byte_range,
            **{
                "If-None-Match": if_none_match,
                "If-Range": if_range,
                "X-Share-Password": password,
            },
        )
        async with self._http.stream(
            "GET", self._share_content_path(token), headers=headers
        ) as response:
            if response.status_code == 304:
                raise NotModifiedError(response)
            if not response.is_success:
                _ = await response.aread()
            raise_for_response(response)
            yield response.aiter_bytes(chunk_size)

    async def download_share(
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
            async with self.open_share(
                token,
                byte_range=byte_range,
                if_none_match=if_none_match,
                if_range=if_range,
                chunk_size=chunk_size,
                password=password,
            ) as chunks:
                return b"".join([chunk async for chunk in chunks])
        except NotModifiedError:
            return None

    async def download_share_to(
        self,
        token: str,
        destination: str | Path,
        *,
        byte_range: str | None = None,
        chunk_size: int = 1 << 20,
        password: str | None = None,
    ) -> bool:
        try:
            async with self.open_share(
                token, byte_range=byte_range, chunk_size=chunk_size, password=password
            ) as chunks:
                handle = cast(BinaryIO, await asyncio.to_thread(Path(destination).open, "wb"))
                try:
                    async for chunk in chunks:
                        _ = await asyncio.to_thread(handle.write, chunk)
                finally:
                    await asyncio.to_thread(handle.close)
            return True
        except NotModifiedError:
            return False

    async def head_share(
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
        response = await self._http.head(self._share_content_path(token), headers=headers)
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

    async def create_upload(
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
        response = await self._request("POST", "api/v1/uploads", json=body)
        raise_for_response(response)
        return UploadSession.from_dict(_dict(response))

    async def list_uploads(self, *, limit: int = 100) -> list[UploadSession]:
        payload = _dict(await self._request("GET", "api/v1/uploads", params={"limit": limit}))
        return cast(list[UploadSession], _items(payload, UploadSession.from_dict))

    async def get_upload(self, upload_id: UUID | str) -> UploadSession:
        response = await self._request("GET", f"api/v1/uploads/{upload_id}")
        raise_for_response(response)
        return UploadSession.from_dict(_dict(response))

    async def upload_part(self, upload_id: UUID | str, part_number: int, data: bytes) -> UploadPart:
        response = await self._request(
            "PUT",
            f"api/v1/uploads/{upload_id}/parts/{part_number}",
            headers={"Content-Type": "application/octet-stream"},
            content=data,
        )
        raise_for_response(response)
        return UploadPart.from_dict(_dict(response))

    async def complete_upload(
        self, upload_id: UUID | str, *, expected_hash: str | None = None
    ) -> File:
        body = clean_json(hash=expected_hash)
        response = await self._request("POST", f"api/v1/uploads/{upload_id}/complete", json=body)
        raise_for_response(response)
        return File.from_dict(_dict(response))

    async def abort_upload(self, upload_id: UUID | str) -> None:
        raise_for_response(await self._request("DELETE", f"api/v1/uploads/{upload_id}"))

    async def upload_multipart(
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
        """Upload a seekable source in parts, resuming an existing session."""
        total = source_size(source)
        if upload_id is None:
            session = await self.create_upload(
                name,
                total,
                content_type=content_type,
                expected_hash=expected_hash,
                part_size=part_size,
            )
        else:
            session = await self.get_upload(upload_id)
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
                data = await asyncio.to_thread(handle.read, length)
                if len(data) != length:
                    raise OSError(f"short read for part {number}: {len(data)} != {length}")
                _ = await self.upload_part(session.id, number, data)
                uploaded += length
                if progress is not None:
                    progress(uploaded, total)
        return await self.complete_upload(session.id, expected_hash=expected_hash)
