from __future__ import annotations

import asyncio
import glob
import re
import threading
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

from cmipget.core.concurrency import _gather_or_cancel as _gather_or_cancel
from cmipget.models import FileDownloadResult
from cmipget.transfer.accounting import _current
from cmipget.transfer.errors import _CancelledError

T = TypeVar("T")
ProgressCallback = Callable[[int, int, int, int, str | None], None | Awaitable[None]]
FileCompleteCallback = Callable[[FileDownloadResult], None | Awaitable[None]]
_SEG_RE = re.compile(r"(0|[1-9][0-9]*)-(0|[1-9][0-9]*)[.]seg")

async def _write_thread(fn: Callable[..., T], *args: Any, stop: threading.Event | None = None) -> T:
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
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

def _check_cancel(ev: asyncio.Event | None) -> None:
    if ev is not None and ev.is_set():
        raise _CancelledError("Download cancelled.")

def _assert_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to operate on symlink path: {path}")

def _saved_segments(dest: Path) -> Iterator[tuple[Path, int, int]]:
    pfx = f"{dest.name}.part."
    for p in dest.parent.glob(f"{glob.escape(pfx)}*.seg"):
        if (m := _SEG_RE.fullmatch(p.name[len(pfx) :])) and p.is_file():
            if (s := int(m[1])) <= (e := int(m[2])):
                yield p, s, e

def _cleanup_segments(dest: Path, *, discard: bool = True) -> None:
    accounting = _current()
    for path, _, _ in _saved_segments(dest):
        if accounting and discard:
            accounting.discard(path)
        path.unlink(missing_ok=True)
