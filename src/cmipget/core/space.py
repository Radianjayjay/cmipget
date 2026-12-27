from __future__ import annotations

import math
import shutil
from pathlib import Path

_DISK_BUFFER_BYTES = 100 * 1024 * 1024
def _free_disk_bytes(target_dir: Path) -> int:
    if target_dir.exists():
        return shutil.disk_usage(target_dir).free
    anchor = target_dir.resolve()
    while not anchor.exists() and anchor.parent != anchor:
        anchor = anchor.parent
    return shutil.disk_usage(anchor).free
def _transfer_limits(
    free: int, size: int, max_gb: float | None, unknown: bool = False,
    pending_files: int | None = None,
) -> tuple[bool, bool]:
    if max_gb is not None and (not math.isfinite(max_gb) or max_gb < 0):
        raise ValueError("max_total_gb must be finite and non-negative")
    need = unknown or size > 0 or bool(pending_files and pending_files > 0)
    return (not need) or free > size + _DISK_BUFFER_BYTES, max_gb is not None and (
        unknown or size > max_gb * 1024**3
    )
