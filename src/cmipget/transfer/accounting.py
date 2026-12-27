from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


@dataclass
class _Bytes:
    initialized: bool = False
    preexisting: int = 0
    received: int = 0


class _ByteAccounting:
    """Per-file wire bytes and the provenance of bytes still retained on disk."""

    def __init__(self) -> None:
        self.received = 0
        self.reused = 0
        self.wasted = 0
        self._bytes: dict[object, _Bytes] = {}

    def observe(self, key: object, size: int) -> None:
        entry = self._bytes.setdefault(key, _Bytes())
        if not entry.initialized:
            entry.initialized = True
            entry.preexisting = max(0, size)
            self.reused += entry.preexisting

    def receive(self, key: object, size: int) -> None:
        if size <= 0:
            return
        entry = self._bytes.setdefault(key, _Bytes(initialized=True))
        entry.initialized = True
        entry.received += size
        self.received += size

    def reject(self, key: object, size: int) -> None:
        entry = self._bytes.get(key)
        if entry is None or size <= 0:
            return
        discarded = min(size, entry.received)
        entry.received -= discarded
        self.wasted += discarded

    def discard(self, key: object) -> None:
        if (entry := self._bytes.pop(key, None)) is not None:
            self.reused -= entry.preexisting
            self.wasted += entry.received

    def discard_ranges(self, path: Path) -> None:
        for key in [k for k in self._bytes if isinstance(k, tuple) and k[:2] == ("range", path)]:
            self.discard(key)

    def discard_path(self, path: Path) -> None:
        self.discard(path)
        self.discard_ranges(path)

    def move(self, sources: list[object], target: object) -> None:
        destination = self._bytes.setdefault(target, _Bytes(initialized=True))
        destination.initialized = True
        for source in sources:
            if source == target or (entry := self._bytes.pop(source, None)) is None:
                continue
            destination.preexisting += entry.preexisting
            destination.received += entry.received

    def move_ranges(self, path: Path, target: object) -> None:
        keys = [k for k in self._bytes if isinstance(k, tuple) and k[:2] == ("range", path)]
        self.move(keys, target)

    def promote_range_prefix(self, path: Path, target: object, prefix: int) -> None:
        """Transfer contiguous prefix bytes from range slots to target; discard the rest."""
        keys = sorted(
            (k for k in self._bytes if isinstance(k, tuple) and k[:2] == ("range", path)),
            key=lambda k: k[2],
        )
        dest = self._bytes.setdefault(target, _Bytes(initialized=True))
        dest.initialized = True
        rem = max(0, prefix)
        for key in keys:
            entry = self._bytes.pop(key)
            keep_pre = min(rem, entry.preexisting)
            rem -= keep_pre
            keep_rec = min(rem, entry.received)
            rem -= keep_rec
            dest.preexisting += keep_pre
            dest.received += keep_rec
            self.reused -= entry.preexisting - keep_pre
            self.wasted += entry.received - keep_rec


_accounting: ContextVar[_ByteAccounting | None] = ContextVar("cmipget_accounting", default=None)


def _current() -> _ByteAccounting | None:
    return _accounting.get()


def _range_key(path: Path, index: int) -> tuple[str, Path, int]:
    return ("range", path, index)
