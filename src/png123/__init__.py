"""Python SDK for the 123png-server HTTP API.

The package exposes synchronous :class:`Client` and asynchronous
:class:`AsyncClient` classes. Both share typed models and error handling.
"""

from .async_client import AsyncClient
from .client import Client
from .errors import APIError, NotModifiedError, P2PError, P2PIntegrityError, P2PTicketError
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
    P2PPeerRoute,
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
    "LoginSession",
    "NotModifiedError",
    "P2PDownloadResult",
    "P2PError",
    "P2PIntegrityError",
    "P2PManifest",
    "P2PPeer",
    "P2PPeerRegistration",
    "P2PPeerRoute",
    "P2PTicketError",
    "Page",
    "Session",
    "Share",
    "ShareCreateResult",
    "UploadPart",
    "UploadSession",
    "User",
    "Whoami",
]

__version__ = "0.2.0"
