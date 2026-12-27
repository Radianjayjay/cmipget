from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from cmipget.core.security import has_control_chars

_STRICT_BAD_RE = re.compile(r"[\x00-\x1f\x7f\s?#%]")
_NC_BAD_RE = re.compile(r"[\x00-\x1f\x7f\s?#%/\\]|\.\.")
def _assert_no_symlink_components(
    path: Path, root: Path, *, checked_dirs: set[Path] | None = None
) -> Path:
    root_ok = checked_dirs is not None and root in checked_dirs
    if root_ok:
        par_s, name = os.path.split(cur_s := os.fspath(path))
        if name not in ("", ".", "..") and (
            par_s == os.fspath(root) or Path(par_s) in checked_dirs  # type: ignore[operator]
        ):
            if os.path.islink(cur_s):
                raise ValueError(f"Refusing symlink in destination path: {path}")
            return path
    cur, seen = path, []
    while cur != root and cur.parent != cur and (checked_dirs is None or cur not in checked_dirs):
        if os.path.islink(cur):
            raise ValueError(f"Refusing symlink in destination path: {cur}")
        if cur != path:
            seen.append(cur)
        cur = cur.parent
    if not (
        root_ok and (cur == root or cur in checked_dirs) and ".." not in path.parts  # type: ignore[operator]
    ):
        if not (path := path.resolve()).is_relative_to(root):
            raise ValueError(f"Destination path escapes output_dir: {path}")
    if checked_dirs is not None:
        checked_dirs.update(seen)
    return path
def safe_rel_path(text: str, *, strict: bool = False) -> Path | None:
    if not text or (_STRICT_BAD_RE.search(text) if strict else has_control_chars(text)):
        return None
    posix = PurePosixPath(text.replace("\\", "/"))
    parts = [p for p in posix.parts if p not in ("", ".")]
    return None if (posix.is_absolute() or not parts or any(p == ".." or ":" in p for p in parts)) else Path(*parts)  # noqa: E501
def is_safe_nc_name(name: str) -> bool:
    return bool(name and name.endswith(".nc") and not _NC_BAD_RE.search(name))
