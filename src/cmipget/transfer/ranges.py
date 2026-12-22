"""Bounded progress table for concurrent writes to one temporary file."""

from __future__ import annotations

import re
import struct
from contextlib import suppress
from pathlib import Path

from cmipget.transfer.common import _assert_not_symlink

_COUNT = struct.Struct("<Q")


class RangeFile:
    """Each worker owns a disjoint span. The table is a hint, never proof of integrity."""

    def __init__(self, dest: Path, size: int, digest: str, count: int):
        self.path = dest.with_name(dest.name + ".part.ranges")
        self.table = self.path.with_suffix(".ranges.map")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for path in (self.path, self.table):
            _assert_not_symlink(path)
        if self.table.exists():
            if not self.path.is_file() or not self.table.is_file():
                raise ValueError(f"Incomplete range pair: {self.table}")
            with self.table.open("rb") as fh:
                self.header = fh.readline(256)
            match = re.fullmatch(
                rb"cmipget ranges 2 (\d+) (\d+) ([0-9a-f]{64}) (\d+) (\d+)\n", self.header
            )
            if not match:
                raise ValueError(f"Unrecognized range map: {self.table}")
            self.count = int(match[2])
            st = self.path.stat()
            if not (
                2 <= self.count <= min(size, 65536)
                and st.st_size == size
                and st.st_nlink == 1
                and self.header == self._header(size, digest, st)
                and self.table.stat().st_size == len(self.header) + self.count * _COUNT.size
            ):
                raise ValueError(f"Mismatched range files, preserved at {self.path}")
            return
        if not count:
            raise FileNotFoundError(self.table)
        self.count = count
        with self.path.open("xb") as fh:
            fh.truncate(size)
        self.header = self._header(size, digest, self.path.stat())
        with self.table.open("xb") as fh:
            fh.write(self.header)
            fh.truncate(len(self.header) + count * _COUNT.size)

    def _header(self, size, digest, st):
        return f"cmipget ranges 2 {size} {self.count} {digest} {st.st_dev} {st.st_ino}\n".encode()

    @classmethod
    def cleanup(cls, dest, size, digest):
        # Only remove a matching pair after a verified fallback has committed.
        with suppress(OSError, ValueError):
            if dest.with_name(dest.name + ".part.ranges.map").is_file():
                pair = cls(dest, size, digest, 0)
                pair.path.unlink()
                pair.table.unlink()

    def offset(self, index: int, length: int) -> int:
        with self.table.open("rb") as fh:
            fh.seek(len(self.header) + index * _COUNT.size)
            (saved,) = _COUNT.unpack(fh.read(_COUNT.size))
        return saved if saved <= length else 0

    def save(self, index: int, value: int) -> None:
        with self.table.open("r+b", buffering=0) as fh:
            fh.seek(len(self.header) + index * _COUNT.size)
            fh.write(_COUNT.pack(value))
