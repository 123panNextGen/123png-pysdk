"""SDK exceptions."""

from __future__ import annotations

from typing import Any

import httpx


class APIError(Exception):
    """An error returned by the 123png-server API.

    ``status_code`` is the HTTP status, ``code`` is the stable machine-readable
    error code (for example ``not_found`` or ``quota_exceeded``), and
    ``request_id`` can be used when reporting a server-side problem.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        request_id: str | None = None,
        response: httpx.Response | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.request_id = request_id
        self.response = response
        super().__init__(f"{status_code} {code}: {message}")

    @property
    def is_not_found(self) -> bool:
        return self.status_code == 404

    @property
    def is_conflict(self) -> bool:
        return self.status_code == 409


class P2PError(Exception):
    """A peer-to-peer download failed or no usable peers were available."""


class P2PIntegrityError(P2PError):
    """A peer or fallback response failed manifest/hash verification."""


class P2PTicketError(P2PError):
    """A peer rejected a transfer ticket (for example because it expired)."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"peer rejected ticket: HTTP {status_code}")


class NotModifiedError(APIError):
    """Raised by streaming downloads when ``If-None-Match`` matched."""

    def __init__(self, response: httpx.Response | None = None) -> None:
        super().__init__(304, "not_modified", "content has not changed", response=response)


def error_from_response(response: httpx.Response) -> APIError:
    """Build the richest possible :class:`APIError` from a response."""
    if response.status_code == 304:
        return NotModifiedError(response)
    code = "http_error"
    message = response.reason_phrase or "request failed"
    request_id: str | None = None
    try:
        payload: Any = response.json()
    except (ValueError, httpx.ResponseNotRead, RuntimeError):
        # Streaming/async responses may not have been read yet. Callers that
        # can read the body do so before raising; otherwise use the status.
        payload = None
    if isinstance(payload, dict):
        detail = payload.get("error")
        if isinstance(detail, dict):
            raw_code = detail.get("code")
            raw_message = detail.get("message")
            raw_request_id = detail.get("request_id")
            if isinstance(raw_code, str):
                code = raw_code
            if isinstance(raw_message, str):
                message = raw_message
            if isinstance(raw_request_id, str):
                request_id = raw_request_id
    return APIError(
        response.status_code,
        code,
        message,
        request_id=request_id,
        response=response,
    )


def raise_for_response(response: httpx.Response) -> None:
    """Raise :class:`APIError` for non-2xx responses (except 304)."""
    if response.is_success:
        return
    raise error_from_response(response)
