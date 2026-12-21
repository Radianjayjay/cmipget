import hashlib

import pytest

from tests.fixtures.plans import DATA


def test_merge_space_recovery(tmp_path, monkeypatch):
    import errno

    from cmipget.transfer import segmented as dl

    segments = [tmp_path / str(i) for i in range(2)]
    for path in segments:
        path.write_bytes(DATA)
    part = tmp_path / "file.part"
    readings = iter([10**9, 10**9, 1])
    with monkeypatch.context() as patch:
        patch.setattr(dl, "_free_disk_bytes", lambda _: next(readings))
        with pytest.raises(dl.MergeSpaceError):
            dl._merge_and_hash_segments(segments, part)

    def full(*args):
        raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as patch:
        patch.setattr(type(part), "replace", full)
        with pytest.raises(dl.MergeSpaceError):
            dl._merge_and_hash_segments(segments, part)
    assert set(tmp_path.iterdir()) == set(segments)
    assert dl._merge_and_hash_segments(segments, part) == (
        len(DATA) * 2,
        hashlib.sha256(DATA * 2).hexdigest(),
    )
