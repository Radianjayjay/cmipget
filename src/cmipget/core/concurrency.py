"""Ordered asynchronous work with cancellation of sibling tasks on failure."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from typing import Any, TypeVar

T = TypeVar("T")
R = TypeVar("R")


async def _gather_or_cancel(coros: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    tasks = [asyncio.create_task(c) for c in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def gather_bounded(
    limit: int, items: Iterable[T], fn: Callable[[T], Awaitable[R]]
) -> list[R]:
    """Consume one iterator with at most limit workers and preserve input order."""
    if limit < 1:
        raise ValueError("Concurrency limit must be positive")
    pending = iter(items)
    results = []

    async def worker():
        for item in pending:
            # Reserve the result slot before yielding control to a sibling.
            index = len(results)
            results.append(None)
            results[index] = await fn(item)

    await _gather_or_cancel(worker() for _ in range(limit))
    return results
