from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from cmipget.core.filesystem import stat_identity
from cmipget.core.storage import default_jobs_dir
from cmipget.models import PlannedFile
from cmipget.planning import planner
from cmipget.validation import manifest
from cmipget.validation.verify import verify_manifest


def test_planner_accepts_legacy_verified_stats_cache_and_follows_symlinks(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "out"
    root.mkdir()
    payload = b"climate payload"
    dest = root / "0.nc"
    dest.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    pf = PlannedFile(
        project="cmip6",
        dataset_id="ds",
        filename=dest.name,
        dest_path=str(dest),
        size_bytes=len(payload),
        variable_id="tos",
        sha256=sha,
        urls=["https://node.example.org/0.nc"],
    )
    sig = planner._stat_sig(pf.dest_path)
    assert sig == stat_identity(dest)

    h = hashlib.sha256(str(root).encode()).hexdigest()
    cache = default_jobs_dir() / ".transfers" / h / "verified_stats.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({pf.dest_path: [*sig, sha]}), encoding="utf-8")

    planner._VERIFIED_CACHE.clear()

    def fail_sha(*_: object) -> None:
        raise AssertionError("legacy cache should avoid rehashing")

    monkeypatch.setattr(planner, "compute_sha256", fail_sha)
    planner._verify_existing([(pf, None, None, dest)], root, verify=True, roots=None)

    assert pf.status == "skip_verified"
    assert pf._verified == (dest, sha, *sig)

    link = root / "link.nc"
    link.symlink_to(dest)
    assert planner._stat_sig(link) == sig
    assert planner._stat_sig(root) is None
    assert planner._stat_sig(root / "missing.nc") is None


def test_manifest_cache_follows_symlinks_and_reuses_central_stat_identity(
    tmp_path: Path, monkeypatch
) -> None:
    real = tmp_path / "real-manifest.json"
    first = {"files": {"a.nc": {"filename": "a.nc", "size_bytes": 1, "sha256": "a" * 64}}}
    second = {"files": {"a.nc": {"filename": "a.nc", "size_bytes": 2, "sha256": "b" * 64}}}
    real.write_text(json.dumps(first), encoding="utf-8")
    link = tmp_path / "manifest.json"
    link.symlink_to(real)

    cache: dict = {}
    monkeypatch.setattr(manifest, "_MANIFEST_CACHE", cache)
    assert manifest._stat_key(link) == stat_identity(link)
    assert manifest._load_entries(link)["a.nc"]["sha256"] == "a" * 64
    assert len(cache) == 1

    before = real.stat()
    real.write_text(json.dumps(second), encoding="utf-8")
    os.utime(real, ns=(before.st_atime_ns, before.st_mtime_ns + 5_000_000))
    assert manifest._load_entries(link)["a.nc"]["sha256"] == "b" * 64
    assert len(cache) == 1


def test_manifest_verify_accepts_existing_state_with_central_identity(tmp_path: Path) -> None:
    payload = b"abc"
    dest = tmp_path / "a.nc"
    dest.write_bytes(payload)
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    "a.nc": {
                        "filename": "a.nc",
                        "size_bytes": len(payload),
                        "sha256": hashlib.sha256(payload).hexdigest(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert verify_manifest(tmp_path).ok == 1
