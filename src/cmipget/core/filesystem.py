from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

fcntl = import_module("fcntl") if find_spec("fcntl") else None
msvcrt = import_module("msvcrt") if find_spec("msvcrt") else None


@contextmanager
def file_lock(lock_path: Path, *, blocking: bool = True) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise ValueError(f"Refusing symlink lock file: {lock_path}")
    if fcntl is None and msvcrt is None:
        if not blocking:
            raise OSError("Output locking unavailable on this platform")
        yield
        return
    with lock_path.open("a+b") as fh:
        fd = fh.fileno()
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        else:
            if not lock_path.stat().st_size:
                fh.write(b"\0")
            while True:
                fh.seek(0)
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if blocking and exc.errno == errno.EDEADLK:
                        continue
                    raise
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(fd, fcntl.LOCK_UN)
            else:
                fh.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def _identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def stat_identity(path: Path | str) -> tuple[int, int, int, int, int]:
    """Identify a file version by stat metadata, following symlinks."""
    return _identity(os.stat(path))


def regular_file_identity(path: Path | str) -> tuple[int, int, int, int, int] | None:
    """Return stat_identity for a regular file, or None if unavailable."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return _identity(st) if stat.S_ISREG(st.st_mode) else None


def fingerprint(path: Path, sha: str | None) -> tuple:
    return (path, sha, *stat_identity(path))


def writer_lock(root: Path):
    return file_lock(root / ".cmipget.writer.lock", blocking=False)


def default_cache_dir() -> Path:
    env = os.environ.get("CMIPGET_CACHE_DIR", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".cache" / "cmipget"
