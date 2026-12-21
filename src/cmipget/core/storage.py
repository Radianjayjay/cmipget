from __future__ import annotations

import os
import tempfile
from pathlib import Path


def default_jobs_dir() -> Path:
    env = os.environ.get("CMIPGET_JOBS_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".cmipget" / "jobs").resolve()


def _atomic_write_json(path: Path, data: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
            mode="w",
            newline="\n",
            encoding="utf-8",
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
