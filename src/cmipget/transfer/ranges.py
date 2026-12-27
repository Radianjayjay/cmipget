from __future__ import annotations

import mmap
import os
import re
import struct
import sys
from contextlib import suppress
from pathlib import Path

from cmipget.transfer.common import _assert_not_symlink

_COUNT, _U64 = struct.Struct("<Q"), 1 << 64
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HDR_RE = re.compile(rb"cmipget ranges 2 (\d+) (\d+) ([0-9a-f]{64}) (\d+) (\d+)\n")
_HAS_PWRITE = hasattr(os, "pread") and hasattr(os, "pwrite")
_FLAGS = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)

def _read_hdr(table: Path) -> bytes:
    with table.open("rb") as fh:
        return fh.readline(256)

def _hdr_count(table: Path, hdr: bytes, size: int, digest: str) -> int:
    m = _HDR_RE.fullmatch(hdr)
    if (m and int(m[1]) == size and size >= 2 and 2 <= (c := int(m[2])) <= min(size, 65536)
            and m[3].decode() == digest and table.stat().st_size == len(hdr) + c * 8):
        return c
    return 0

class RangeFile:
    def __init__(self, dest: Path, size: int, digest: str, count: int):
        self._fd, self._mm, self._u64, self._hdr_len = None, None, None, 0
        self.path = dest.with_name(dest.name + ".part.ranges")
        self.table = self.path.with_suffix(".ranges.map")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for p in (self.path, self.table):
            _assert_not_symlink(p)
        if self.table.exists():
            if not (self.path.is_file() and self.table.is_file()):
                raise ValueError(f"Incomplete range pair: {self.table}")
            self.header, st = _read_hdr(self.table), self.path.stat()
            if not (hm := _HDR_RE.fullmatch(self.header)):
                raise ValueError(f"Unrecognized range map: {self.table}")
            self.count = _hdr_count(self.table, self.header, size, digest)
            ino_ok = int(hm[5]) == st.st_ino and (st.st_ino != 0 or int(hm[4]) == st.st_dev)
            if not (self.count and st.st_size == size and st.st_nlink == 1 and ino_ok):
                raise ValueError(f"Mismatched range files, preserved at {self.path}")
            return self._open_map()
        if not count:
            raise FileNotFoundError(self.table)
        if size < 2 or not (2 <= count <= min(size, 65536)):
            raise ValueError(f"Invalid range geometry: size={size}, count={count}")
        if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
            raise ValueError(f"Invalid SHA-256 digest: {digest!r}")
        self.count = count
        partial = self.path.open("xb")
        created_map = False
        try:
            with partial:
                partial.truncate(size)
            self.header = self._header(size, digest, self.path.stat())
            with self.table.open("xb") as fh:
                created_map = True
                fh.write(self.header)
                fh.truncate(len(self.header) + count * 8)
            self._open_map()
        except BaseException:
            self.close()
            if created_map:
                self.table.unlink(missing_ok=True)
            self.path.unlink(missing_ok=True)
            raise
    def _open_map(self) -> None:
        self._hdr_len = len(self.header)
        with suppress(OSError):
            self._fd = os.open(self.table, _FLAGS)
        if self._fd is not None:
            with suppress(OSError, ValueError):
                self._mm = mmap.mmap(self._fd, 0)
                if sys.byteorder == "little":
                    self._u64 = memoryview(self._mm)[self._hdr_len :].cast("Q")
    def close(self) -> None:
        for attr, fn in (("_u64", lambda x: x.release()), ("_mm", lambda x: x.close()),
                         ("_fd", os.close)):
            if (obj := getattr(self, attr)) is not None:
                setattr(self, attr, None)
                with suppress(OSError, ValueError):
                    fn(obj)
    def __enter__(self) -> RangeFile: return self  # noqa: E701
    def __exit__(self, *_exc: object) -> None: self.close()  # noqa: E701
    def __del__(self) -> None: self.close()  # noqa: E701
    def _header(self, size: int, digest: str, st: os.stat_result) -> bytes:
        return f"cmipget ranges 2 {size} {self.count} {digest} {st.st_dev} {st.st_ino}\n".encode()
    @classmethod
    def finish_interrupted_promotion(
        cls, dest: Path, size: int, digest: str, part_path: Path
    ) -> int:
        """Complete a prefix promotion interrupted between truncate() and replace()."""
        path = dest.with_name(dest.name + ".part.ranges")
        table = path.with_suffix(".ranges.map")
        if (
            not path.is_file()
            or not table.is_file()
            or path.is_symlink()
            or table.is_symlink()
            or part_path.is_symlink()
        ):
            return 0
        hdr = _read_hdr(table)
        hm = _HDR_RE.fullmatch(hdr)
        count = _hdr_count(table, hdr, size, digest)
        if not (hm and count):
            return 0
        st = path.stat()
        ino_ok = int(hm[5]) == st.st_ino and (st.st_ino != 0 or int(hm[4]) == st.st_dev)
        if not (ino_ok and st.st_nlink == 1 and 0 < st.st_size < size):
            return 0
        # Match segmented._ranges() geometry: remainder goes to the final range.
        w = size // count
        with table.open("rb") as fh:
            fh.seek(len(hdr))
            raw = fh.read(count * 8)
        if len(raw) != count * 8:
            return 0
        prefix = 0
        for idx in range(count):
            length = (size - idx * w) if idx == count - 1 else w
            off = _COUNT.unpack_from(raw, idx * 8)[0]
            off = off if off <= length else 0
            prefix += off
            if off < length:
                break
        if prefix != st.st_size:
            return 0
        existing = part_path.stat().st_size if part_path.is_file() else 0
        if prefix > existing:
            path.replace(part_path)
            table.unlink(missing_ok=True)
            return prefix
        path.unlink(missing_ok=True)
        table.unlink(missing_ok=True)
        return 0

    @classmethod
    def cleanup(cls, dest: Path, size: int, digest: str) -> None:
        with suppress(OSError, ValueError):
            path = dest.with_name(dest.name + ".part.ranges")
            table = path.with_suffix(".ranges.map")
            if table.is_symlink() or not table.is_file():
                return
            if path.exists() or path.is_symlink():
                with cls(dest, size, digest, 0) as pair:
                    pass
                pair.path.unlink(missing_ok=True)
                pair.table.unlink(missing_ok=True)
            elif _hdr_count(table, _read_hdr(table), size, digest):
                table.unlink(missing_ok=True)
    def _slow(self, idx: int, val: int | None = None) -> int:
        if not (0 <= idx < self.count):
            raise IndexError(f"Range index {idx} out of bounds for count={self.count}")
        pos = self._hdr_len + (idx << 3)
        if val is None:
            if self._mm is not None:
                return _COUNT.unpack_from(self._mm, pos)[0]
            if self._fd is not None and _HAS_PWRITE:
                return _COUNT.unpack(os.pread(self._fd, 8, pos))[0]
            with self.table.open("rb") as fh:
                fh.seek(pos)
                return _COUNT.unpack(fh.read(8))[0]
        if not (0 <= val < _U64):
            raise ValueError(f"Invalid range offset: {val}")
        if self._mm is not None:
            _COUNT.pack_into(self._mm, pos, val)
        elif self._fd is not None and _HAS_PWRITE:
            if os.pwrite(self._fd, _COUNT.pack(val), pos) != 8:
                raise OSError("Short range table write")
        else:
            with self.table.open("r+b", buffering=0) as fh:
                fh.seek(pos)
                if fh.write(_COUNT.pack(val)) != 8:
                    raise OSError("Short range table write")
        return val
    def offset(self, index: int, length: int) -> int:
        if length < 0:
            raise ValueError(f"Invalid segment length: {length}")
        if index < 0:
            raise IndexError(f"Range index {index} out of bounds for count={self.count}")
        saved = self._u64[index] if self._u64 is not None else self._slow(index)
        return saved if saved <= length else 0
    def save(self, index: int, value: int) -> None:
        if index < 0:
            raise IndexError(f"Range index {index} out of bounds for count={self.count}")
        if (u64 := self._u64) is not None:
            u64[index] = value
            return
        self._slow(index, value)
    def contiguous_prefix(self, ranges: list[tuple[int, int]]) -> int:
        total = 0
        for idx, (start, end) in enumerate(ranges):
            length = end - start + 1
            off = self.offset(idx, length)
            total += off
            if off < length:
                break
        return total
