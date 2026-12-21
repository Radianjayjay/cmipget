from __future__ import annotations

import time
from email.utils import parsedate_to_datetime

import httpx

from cmipget.transfer.errors import _Cooling, _SegmentFailedError


def _is_non_retryable_http(exc: Exception) -> bool:
    if isinstance(exc, _Cooling):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return (400 <= code < 500 and code != 408) or bool(_failure(exc)[1])
    return False


def _failure(exc):
    cause = exc.__cause__ if isinstance(exc, _SegmentFailedError) else exc
    if isinstance(cause, _Cooling):
        return cause.args
    if isinstance(cause, httpx.ConnectError) and "certificate" in str(cause).lower():
        return "TLS_CERTIFICATE", 0
    if isinstance(cause, httpx.HTTPStatusError):
        code = cause.response.status_code
        value = cause.response.headers.get("Retry-After", "")
        delay = 0.0
        if value:
            try:
                delay = (
                    int(value)
                    if value.isdigit()
                    else parsedate_to_datetime(value).timestamp() - time.time()
                )
            except (ValueError, TypeError, OverflowError):
                pass
        return f"HTTP_{code}", min(86400, max(0, delay))
    return type(cause).__name__ if cause else "NoReplica", 0


def _retry_delay(attempt: int, retry_after: float) -> float:
    return max(retry_after, min(21600, 60 * 5**attempt))


def _is_hard_host_error(exc: Exception) -> bool:
    """Return True for host-wide outages (ConnectError/Timeout/403), NOT per-file 404."""
    for err in (exc, exc.__cause__):
        if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout)):
            return True
        if isinstance(err, httpx.HTTPStatusError) and err.response.status_code == 403:
            return True
    return False
