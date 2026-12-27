from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path


def compute_sha256(path: Path, chunk_size: int = 1024 * 1024, *, cancelled=None) -> str:
    with path.open("rb") as fh:
        if cancelled is None and hasattr(hashlib, "file_digest"):
            return hashlib.file_digest(fh, "sha256").hexdigest()
        h = hashlib.sha256()
        buf = memoryview(bytearray(min(chunk_size, max(1, path.stat().st_size))))
        while True:
            if cancelled and cancelled():
                raise asyncio.CancelledError
            if not (n := fh.readinto(buf)):
                return h.hexdigest()
            h.update(buf[:n])
def _file_matches_local(
    path: Path, size_bytes: int | None, sha256: str | None, *, verify_existing: bool
) -> bool:
    if not path.is_file():
        return False
    sz = path.stat().st_size
    if verify_existing and sha256:
        return (size_bytes is None or sz == size_bytes) and compute_sha256(path) == sha256.lower()
    return size_bytes is not None and sz == size_bytes
