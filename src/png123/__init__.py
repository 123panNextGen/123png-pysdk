"""Python SDK for the 123png-server HTTP API.

The package exposes synchronous :class:`Client` and asynchronous
:class:`AsyncClient` classes. Both share typed models and error handling.
"""

from .async_client import AsyncClient
from .client import Client
from .errors import APIError, NotModifiedError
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
    Page,
    Session,
    Share,
    ShareCreateResult,
    UploadPart,
    UploadSession,
    User,
    Whoami,
)

__all__ = [
    "APIError",
    "APIKey",
    "APIKeyCreateResult",
    "AsyncClient",
    "AuthResult",
    "BatchDeleteResult",
    "BatchRestoreResult",
    "BlobProbe",
    "Client",
    "ContentInfo",
    "File",
    "Health",
    "NotModifiedError",
    "Page",
    "Session",
    "Share",
    "ShareCreateResult",
    "UploadPart",
    "UploadSession",
    "User",
    "Whoami",
]

__version__ = "0.1.0"
