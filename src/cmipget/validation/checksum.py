from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from pathlib import Path


def compute_sha256(
    path: Path, chunk_size: int = 1024 * 1024, *, cancelled: Callable[[], bool] | None = None
) -> str:
    """Compute SHA-256 hex digest using streaming reads."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        buffer = memoryview(bytearray(min(chunk_size, max(1, path.stat().st_size))))
        while True:
            if cancelled and cancelled():
                raise asyncio.CancelledError
            n = fh.readinto(buffer)
            if not n:
                break
            h.update(buffer[:n])
    return h.hexdigest()


def _file_matches_local(
    path: Path,
    size_bytes: int | None,
    sha256: str | None,
    *,
    verify_existing: bool,
) -> bool:
    if not path.is_file():
        return False
    actual_size = path.stat().st_size
    size_ok = size_bytes is None or actual_size == size_bytes
    if verify_existing and sha256:
        return size_ok and compute_sha256(path) == sha256.lower()
    return size_bytes is not None and actual_size == size_bytes
