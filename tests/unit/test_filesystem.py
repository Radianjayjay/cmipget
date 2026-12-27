from __future__ import annotations

from pathlib import Path

import pytest

from cmipget.core.filesystem import (
    fingerprint,
    regular_file_identity,
    stat_identity,
    writer_lock,
)
from cmipget.jobs import journal


def test_stat_identity_and_fingerprint_follow_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "data.nc"
    target.write_bytes(b"abc")
    link = tmp_path / "link.nc"
    link.symlink_to(target)

    ident = stat_identity(target)
    assert len(ident) == 5
    assert ident[2] == 3
    assert stat_identity(link) == ident
    assert regular_file_identity(link) == ident
    assert fingerprint(link, "abc123") == (link, "abc123", *ident)

    target.write_bytes(b"abcdef")
    changed = stat_identity(link)
    assert changed != ident
    assert changed[2] == 6


def test_regular_file_identity_rejects_missing_directories_and_broken_links(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "dir"
    directory.mkdir()
    broken = tmp_path / "broken"
    broken.symlink_to(tmp_path / "missing.nc")

    assert regular_file_identity(tmp_path / "missing.nc") is None
    assert regular_file_identity(directory) is None
    assert regular_file_identity(broken) is None
    with pytest.raises(FileNotFoundError):
        stat_identity(tmp_path / "missing.nc")


def test_writer_lock_rejects_symlink_and_conflicts_with_active_writer(tmp_path: Path) -> None:
    lock_path = tmp_path / ".cmipget.writer.lock"
    target = tmp_path / "target"
    target.write_text("", encoding="utf-8")
    lock_path.symlink_to(target)
    with pytest.raises(ValueError, match="Refusing symlink lock file"):
        with writer_lock(tmp_path):
            pass

    lock_path.unlink()
    with writer_lock(tmp_path):
        assert lock_path.is_file()
        with pytest.raises(OSError):
            with writer_lock(tmp_path):
                pass


def test_journal_reexports_core_identity_and_writer_lock(tmp_path: Path) -> None:
    target = tmp_path / "data.nc"
    target.write_bytes(b"abc")
    link = tmp_path / "alias.nc"
    link.symlink_to(target)

    assert journal.fingerprint is fingerprint
    assert journal.writer_lock is writer_lock
    assert journal.fingerprint(link, None) == fingerprint(link, None)
    with journal.writer_lock(tmp_path):
        assert (tmp_path / ".cmipget.writer.lock").is_file()
