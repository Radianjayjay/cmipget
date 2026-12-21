from __future__ import annotations

from pathlib import Path


def _assert_no_symlink_components(cand: Path, root: Path) -> Path:
    cur = cand
    while cur != root and cur.parent != cur:
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink in destination path: {cur}")
        cur = cur.parent
    dest = cand.resolve()
    if not dest.is_relative_to(root):
        raise ValueError(f"Destination path escapes output_dir: {dest}")
    return dest
