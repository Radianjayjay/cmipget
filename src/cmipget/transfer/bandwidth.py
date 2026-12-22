from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar

import httpx

from cmipget.transfer.errors import _Cooling, _StallError
from cmipget.transfer.retry import _failure


class _Pacer:
    """Share one byte budget between all streams of a transfer."""

    def __init__(self, rate_kib: int):
        self.bps = rate_kib * 1024
        self.deadline = 0.0

    async def consume(self, n: int):
        now = time.monotonic()
        self.deadline = max(now, self.deadline) + n / self.bps
        await asyncio.sleep(self.deadline - now)


class _Budget:
    def __init__(self, slots: asyncio.Semaphore | None = None):
        self.slots = slots
        self.condition = asyncio.Condition()
        self.limit = 4
        self.speed = 0.0
        self.active = 0
        self.success = 0
        self.until = 0.0
        self.reason = ""
        self.failures = 0

    def observe(self, bps: float):
        if self.speed and bps < self.speed * 0.4:
            self.limit = max(1, self.limit - 1)
            self.success = 0
        self.speed = 0.8 * self.speed + 0.2 * bps if self.speed else bps

    @asynccontextmanager
    async def slot(self):
        async with self.condition:
            await self.condition.wait_for(lambda: self.active < self.limit)
            if self.until > time.monotonic():
                raise _Cooling(self.reason, self.until - time.monotonic())
            self.active += 1
        try:
            if self.slots is None:
                yield
            else:
                async with self.slots:
                    # Other streams can receive Retry-After while this one is queued.
                    if self.until > time.monotonic():
                        raise _Cooling(self.reason, self.until - time.monotonic())
                    yield
        except Exception as exc:
            kind, delay = _failure(exc)
            if kind not in ("HTTP_404", "HTTP_416") and isinstance(
                exc, (httpx.HTTPError, _StallError)
            ):
                self.limit = max(1, self.limit // 2)
                self.success = 0
                self.failures += 1
                if (
                    kind == "HTTP_429"
                    or delay
                    or (
                        self.failures >= 3
                        and kind
                        in (
                            "HTTP_502",
                            "HTTP_503",
                            "HTTP_504",
                            "ConnectTimeout",
                            "ConnectError",
                            "TLS_CERTIFICATE",
                        )
                    )
                ):
                    self.reason = kind
                    self.until = max(self.until, time.monotonic() + (delay or 60))
            raise
        else:
            self.failures = 0
            self.success += 1
            if self.success >= self.limit:
                self.limit = min(16, self.limit + 1)
                self.success = 0
        finally:
            async with self.condition:
                self.active -= 1
                self.condition.notify_all()


_transfer: ContextVar = ContextVar("transfer", default=None)
_pacer: ContextVar[_Pacer | None] = ContextVar("pacer", default=None)
