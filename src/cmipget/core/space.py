from __future__ import annotations

import math
import shutil
from pathlib import Path

_DISK_BUFFER_BYTES = 100 * 1024 * 1024


def _free_disk_bytes(target_dir: Path) -> int:
    anchor = target_dir.resolve()
    while not anchor.exists() and anchor.parent != anchor:
        anchor = anchor.parent
    return shutil.disk_usage(anchor).free


def _transfer_limits(
    free: int, size: int, max_gb: float | None, unknown: bool
) -> tuple[bool, bool]:
    if max_gb is not None and (not math.isfinite(max_gb) or max_gb < 0):
        raise ValueError("max_total_gb must be finite and non-negative")
    disk_ok = (size == 0 and not unknown) or free > size + _DISK_BUFFER_BYTES
    return disk_ok, max_gb is not None and (unknown or size > max_gb * 1024**3)
