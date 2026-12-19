from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_cmipget_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests isolated from host ~/.cache/cmipget and ~/.cmipget/jobs."""
    monkeypatch.setenv("CMIPGET_CACHE_DIR", str(tmp_path / "_cmipget_cache"))
    monkeypatch.setenv("CMIPGET_JOBS_DIR", str(tmp_path / "_cmipget_jobs"))
