from __future__ import annotations

import hashlib
from pathlib import Path


def compute_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute SHA-256 hex digest using streaming reads."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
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
