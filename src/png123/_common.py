"""Internal helpers shared by the sync and async clients."""

from __future__ import annotations

import os
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from io import BytesIO
from mimetypes import guess_type
from pathlib import Path
from typing import Any, BinaryIO, TypeAlias

from httpx import Headers

Source: TypeAlias = bytes | bytearray | memoryview | str | os.PathLike[str] | BinaryIO
ProgressCallback: TypeAlias = Callable[[int, int], None]


def normalize_base_url(base_url: str) -> str:
    value = base_url.strip()
    if not value:
        raise ValueError("base_url must not be empty")
    if "://" not in value:
        value = "http://" + value
    if not value.endswith("/"):
        value += "/"
    return value


def auth_headers(token: str | None, style: str) -> dict[str, str]:
    if not token:
        return {}
    if style == "bearer":
        return {"Authorization": f"Bearer {token}"}
    if style == "header":
        return {"X-API-Key": token}
    raise ValueError("auth_style must be 'bearer' or 'header'")


def clean_params(**kwargs: Any) -> dict[str, Any]:
    return {key: value for key, value in kwargs.items() if value is not None}


def clean_json(**kwargs: Any) -> dict[str, Any]:
    return {key: value for key, value in kwargs.items() if value is not None}


def guess_content_type(name: str, content_type: str | None) -> str:
    if content_type:
        return content_type
    guessed, _ = guess_type(name)
    return guessed or "application/octet-stream"


def iter_chunks(stream: BinaryIO, chunk_size: int = 1 << 20) -> Iterator[bytes]:
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            return
        yield chunk


@contextmanager
def open_source(source: Source) -> Generator[BinaryIO, None, None]:
    """Open a path, wrap bytes, or yield the caller's file object."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        yield BytesIO(bytes(source))
        return
    if isinstance(source, (str, os.PathLike)):
        with Path(source).open("rb") as handle:
            yield handle
        return
    if hasattr(source, "read"):
        yield source
        return
    raise TypeError("source must be bytes, a path, or a readable binary file")


def source_size(source: Source) -> int:
    """Return the number of bytes that will be uploaded from source."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        return len(source)
    if isinstance(source, (str, os.PathLike)):
        return Path(source).stat().st_size
    if hasattr(source, "seek") and hasattr(source, "tell"):
        current = source.tell()
        source.seek(0, os.SEEK_END)
        end = source.tell()
        source.seek(current)
        return end - current
    raise ValueError("source must be seekable to determine its size")


def content_info_headers(
    headers: Headers, status_code: int
) -> tuple[str | None, int | None, str | None, str | None]:
    raw_length = headers.get("Content-Length")
    length: int | None = None
    if raw_length is not None:
        try:
            length = int(raw_length)
        except ValueError:
            length = None
    return (
        headers.get("ETag"),
        length,
        headers.get("Content-Range"),
        headers.get("Accept-Ranges"),
    )
