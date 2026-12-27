from __future__ import annotations

import re
import time
from contextlib import suppress
from datetime import timezone
from email.utils import parsedate_to_datetime

import httpx

_DAYS3 = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_DAYS_FULL = r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
_MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_HTTP_DATE_RE = re.compile(
    rf"^(?:{_DAYS3}, \d{{2}} {_MONTHS} \d{{4}} \d{{2}}:\d{{2}}:\d{{2}} GMT"
    rf"|{_DAYS_FULL}, \d{{2}}-{_MONTHS}-\d{{2}} \d{{2}}:\d{{2}}:\d{{2}} GMT"
    rf"|{_DAYS3} {_MONTHS} (?: \d|\d{{2}}) \d{{2}}:\d{{2}}:\d{{2}} \d{{4}})$"
)


class InsufficientDiskSpaceError(RuntimeError): pass  # noqa: E701
class MergeSpaceError(InsufficientDiskSpaceError):
    def __init__(self, required: int):
        self.required = required
        super().__init__(f"Not enough free space to merge segments. Need {required} bytes.")
class _StallError(RuntimeError): pass  # noqa: E701
class _ChecksumError(RuntimeError): pass  # noqa: E701
class _CancelledError(RuntimeError): pass  # noqa: E701
class _RangeUnsupportedError(RuntimeError): pass  # noqa: E701
class _IfRangeMismatch(_RangeUnsupportedError): pass  # noqa: E701
class _SegmentFailedError(RuntimeError): pass  # noqa: E701
class _ReadabilityError(RuntimeError): pass  # noqa: E701
class _Cooling(RuntimeError): pass  # noqa: E701

_PERMANENT_ERRORS = frozenset(
    {"HTTP_400", "HTTP_401", "HTTP_403", "HTTP_404", "HTTP_410", "ValueError"}
)


def _is_permanent_failure(error_type: str | None) -> bool:
    return bool(error_type and error_type in _PERMANENT_ERRORS)


def _is_non_retryable_http(exc: Exception) -> bool:
    if isinstance(exc, (_Cooling, ValueError)):
        return True
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    c = exc.response.status_code
    return (400 <= c < 500 and c != 408) or bool(_failure(exc)[1])

def _parse_retry_after(raw: str | None) -> float | None:
    val = (raw or "").strip()
    if not val:
        return None
    with suppress(ValueError, TypeError, OverflowError):
        if val.isascii() and val.isdigit():
            return min(86400.0, float(int(val)))
        if not _HTTP_DATE_RE.fullmatch(val):
            return None
        dt = parsedate_to_datetime(val)
        dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        return min(86400.0, max(0.0, dt.timestamp() - time.time()))
    return None


def _parse_retry_after_headers(headers: httpx.Headers) -> float | None:
    raw_vals = headers.get_list("Retry-After")
    return _parse_retry_after(raw_vals[0]) if len(raw_vals) == 1 else None


def _failure(exc: BaseException | None) -> tuple[str, float]:
    c = exc.__cause__ if isinstance(exc, _SegmentFailedError) else exc
    if isinstance(c, _Cooling):
        return c.args
    if isinstance(c, httpx.ConnectError) and "certificate" in str(c).lower():
        return "TLS_CERTIFICATE", 0
    if isinstance(c, httpx.HTTPStatusError):
        parsed = _parse_retry_after_headers(c.response.headers)
        return f"HTTP_{c.response.status_code}", parsed if parsed is not None else 0.0
    return type(c).__name__ if c else "NoReplica", 0

def _retry_delay(attempt: int, retry_after: float) -> float:
    return max(retry_after, min(21600, 60 * 5**attempt))

def _is_hard_host_error(exc: Exception) -> bool:
    return any(
        isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
        or (isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 403)
        for e in (exc, exc.__cause__)
    )
