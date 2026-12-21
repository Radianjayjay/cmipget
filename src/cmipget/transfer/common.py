from __future__ import annotations

import asyncio
import glob
import inspect
import re
import threading
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from pathlib import Path
from typing import Any, TypeVar

from cmipget.models import (
    FileDownloadResult,
)
from cmipget.transfer.errors import _CancelledError

T = TypeVar("T")


async def _write_thread(
    func: Callable[..., T], *args: Any, stop: threading.Event | None = None
) -> T:
    # A cancelled waiter must not release the directory lease before the writer stops.
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if stop is not None:
            stop.set()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        raise


ProgressCallback = Callable[
    [int, int, int, int, str | None],
    None | Awaitable[None],
]
FileCompleteCallback = Callable[[FileDownloadResult], None | Awaitable[None]]


async def _gather_or_cancel(coros: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    """Run coroutines concurrently, cancelling siblings if any raises or is cancelled."""
    tasks = [asyncio.create_task(c) for c in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _emit_progress(
    cb: ProgressCallback | None,
    completed: int,
    total: int,
    bytes_done: int,
    total_bytes: int,
    current_file: str | None,
) -> None:
    if cb is None:
        return
    try:
        res = cb(completed, total, bytes_done, total_bytes, current_file)
        if inspect.isawaitable(res):
            await res
    except asyncio.CancelledError:
        raise
    except Exception:
        return


def _check_cancel(cancel_event: asyncio.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _CancelledError("Download cancelled.")


def _assert_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to operate on symlink path: {path}")


def _saved_segments(dest: Path) -> Iterator[tuple[Path, int, int]]:
    """Only consider the decimal byte-range names written by the segment worker."""
    prefix = f"{dest.name}.part."
    for path in dest.parent.glob(f"{glob.escape(prefix)}*.seg"):
        match = re.fullmatch(r"(0|[1-9][0-9]*)-(0|[1-9][0-9]*)[.]seg", path.name[len(prefix) :])
        if match and path.is_file():
            start, end = map(int, match.groups())
            if start <= end:
                yield path, start, end


def _cleanup_segments(dest: Path) -> None:
    for path, _, _ in _saved_segments(dest):
        path.unlink(missing_ok=True)
