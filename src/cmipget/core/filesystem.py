from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]


@contextmanager
def file_lock(lock_path: Path, *, blocking: bool = True) -> Iterator[None]:
    """Acquire an exclusive advisory lock on lock_path, failing closed on symlinks."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise ValueError(f"Refusing symlink lock file: {lock_path}")
    if fcntl is not None:
        with lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        # shortcut: non-POSIX fallback uses msvcrt 1-byte lock on lock_path
        with lock_path.open("a+b") as fh:
            fh.seek(0)
            if lock_path.stat().st_size == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        return
    if not blocking:
        raise OSError("Output locking unavailable on this platform")
    yield


def default_cache_dir() -> Path:
    """Return cmipget cache root evaluated dynamically from CMIPGET_CACHE_DIR."""
    env_dir = os.environ.get("CMIPGET_CACHE_DIR", "").strip()
    return Path(env_dir).expanduser() if env_dir else (Path.home() / ".cache" / "cmipget")
