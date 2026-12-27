from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from time import monotonic as _mono

import httpx

from cmipget.transfer.errors import (
    _Cooling,
    _failure,
    _parse_retry_after_headers,
    _StallError,
)

_COOL_ERRS = frozenset(
    "HTTP_502 HTTP_503 HTTP_504 ConnectTimeout ConnectError TLS_CERTIFICATE".split()
)

class _Pacer:
    def __init__(self, rate_kib: int):
        self.bps, self.deadline = rate_kib * 1024, 0.0
    async def consume(self, n: int) -> None:
        now = _mono()
        self.deadline = max(now, self.deadline) + n / self.bps
        await asyncio.sleep(self.deadline - now)

class _Budget:
    def __init__(self, slots: asyncio.Semaphore | None = None):
        self.slots, self.condition = slots, asyncio.Condition()
        self.limit, self.speed, self.active = 4, 0.0, 0
        self.success, self.until, self.reason, self.failures, self._slow = 0, 0.0, "", 0, 0
    def observe(self, bps: float) -> None:
        if self.speed and bps < self.speed * 0.4:
            self._slow += 1
            if self._slow >= 2:
                self.limit, self.success, self._slow = max(1, self.limit - 1), 0, 0
        else:
            self._slow = 0
        self.speed = 0.8 * self.speed + 0.2 * bps if self.speed else bps
    def _chk_cool(self) -> None:
        if (rem := self.until - _mono()) > 0:
            raise _Cooling(self.reason, rem)
    @asynccontextmanager
    async def slot(self):
        async with self.condition:
            await self.condition.wait_for(lambda: self.active < self.limit or self.until > _mono())
            self._chk_cool()
            self.active += 1
        try:
            async with self.slots if self.slots is not None else nullcontext():
                self._chk_cool()
                yield
        except Exception as exc:
            kind, delay = _failure(exc)
            if kind not in ("HTTP_404", "HTTP_416") and isinstance(
                exc, (httpx.HTTPError, _StallError)
            ):
                self.limit, self.success = max(1, self.limit // 2), 0
                self.failures += 1
                parsed_ra = (
                    _parse_retry_after_headers(exc.response.headers)
                    if isinstance(exc, httpx.HTTPStatusError)
                    else None
                )
                if kind == "HTTP_429" or delay or (self.failures >= 3 and kind in _COOL_ERRS):
                    cool_s = parsed_ra if parsed_ra is not None else (delay or 60)
                    self.reason = kind
                    if cool_s > 0:
                        self.until = max(self.until, _mono() + cool_s)
                        self.limit = 1  # single-probe recovery after cooldown
                        async with self.condition:
                            self.condition.notify_all()
            raise
        else:
            if self.until <= _mono():
                self.failures, self.reason, self.success = 0, "", self.success + 1
                if self.success >= self.limit:
                    self.limit, self.success = min(16, self.limit + 1), 0
        finally:
            async with self.condition:
                self.active -= 1
                self.condition.notify_all()

_transfer: ContextVar = ContextVar("transfer", default=None)
_pacer: ContextVar[_Pacer | None] = ContextVar("pacer", default=None)
