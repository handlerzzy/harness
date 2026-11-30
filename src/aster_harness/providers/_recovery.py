"""Bounded provider recovery policy shared by HTTP and interrupted streams."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}
_OVERFLOW_CODES = {"context_length_exceeded", "context_window_exceeded", "context_overflow"}
_PERMANENT_CODES = {"invalid_api_key", "insufficient_quota", "billing_hard_limit_reached", "quota_exceeded"}


class ProviderFailure(ValueError):
    def __init__(self, message: str, code: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def provider_failure(raw: Any, status: int | None = None) -> ProviderFailure:
    detail = raw.get("error", raw) if isinstance(raw, dict) else raw
    code = (
        str(detail.get("code") or detail.get("type") or "provider_error")
        if isinstance(detail, dict)
        else "provider_error"
    )
    message = str(detail.get("message", detail)) if isinstance(detail, dict) else str(detail)
    if code in _OVERFLOW_CODES:
        return ProviderFailure(message, "context_overflow")
    if code in _PERMANENT_CODES:
        return ProviderFailure(message, code)
    retryable = status in TRANSIENT_STATUSES or code in {"rate_limit_exceeded", "server_error", "overloaded_error"}
    return ProviderFailure(message, code, retryable)


def failure_info(error: BaseException) -> tuple[str, bool]:
    if isinstance(error, ProviderFailure):
        return error.code, error.retryable
    if isinstance(error, httpx.HTTPStatusError):
        return "http_error", error.response.status_code in TRANSIENT_STATUSES
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout", True
    if isinstance(error, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return "transport", True
    return "invalid_response" if isinstance(error, ValueError) else "request_error", False


def retry_after_ms(headers: httpx.Headers) -> float | None:
    value = headers.get("retry-after-ms")
    seconds = False
    if value is None:
        value = headers.get("retry-after")
        seconds = True
    if value is None:
        return None
    try:
        delay = float(value) * (1000 if seconds else 1)
    except ValueError:
        if not seconds:
            return None
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            delay = (when - datetime.now(UTC)).total_seconds() * 1000
        except (ValueError, TypeError, OverflowError):
            return None
    return delay if math.isfinite(delay) and delay >= 0 else None


def retry_delay_ms(base: float, cap: float, retry: int, headers: httpx.Headers) -> float:
    hint = retry_after_ms(headers)
    if hint is not None:
        if hint > cap:
            raise ProviderFailure(
                "Server Retry-After exceeds the configured retry wait limit", "retry_after_exceeds_limit"
            )
        return hint
    # Bound the exponent even for a user-supplied very large attempt limit.
    delay = min(cap, base * 2 ** min(retry - 1, 30))
    return float(min(cap, delay * random.uniform(0.9, 1.1)))
