from __future__ import annotations

from pathlib import Path
from typing import Protocol

from cmipget.models import PlannedFile


class SubsetUnavailableError(RuntimeError):
    """Raised when optional subsetting dependencies (cmipget[subset]) are missing."""


class PostProcessor(Protocol):
    """Hook executed after a downloaded file passes verification (reserved for v0.2 subset)."""

    async def process(self, file_path: Path, item: PlannedFile) -> Path: ...
