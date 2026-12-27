from __future__ import annotations

import os
import tempfile
from pathlib import Path


def default_jobs_dir() -> Path:
    env = os.environ.get("CMIPGET_JOBS_DIR")
    return (Path(env).expanduser() if env else Path.home() / ".cmipget" / "jobs").resolve()
def _atomic_write_bytes(
    path: Path, data: bytes, *, mode: int | None = None, executable: bool = False
) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to write over symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False, mode="wb"
        ) as fh:
            tmp = Path(fh.name)
            fh.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        if executable:
            cur = tmp.stat().st_mode
            os.chmod(tmp, cur | ((cur & 0o444) >> 2) | 0o100)
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
def _atomic_write_json(path: Path, data: str, **kw) -> None:
    _atomic_write_bytes(path, data.encode("utf-8"), **kw)
