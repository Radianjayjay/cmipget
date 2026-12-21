import hashlib
import json
import sys

import httpx
import pytest

from cmipget import (
    diagnose,
    download_plan,
    make_command_validator,
    repair_plan,
)
from tests.fixtures.plans import DATA, plan


def test_command_timeout_unavailable(tmp_path):
    check = make_command_validator(
        f'"{sys.executable}" -c "import time;time.sleep(1)"', timeout=0.02
    )
    assert check(tmp_path, None).status == "unavailable"


def test_adopt_keeps_mismatched_file_out_of_verified_manifest(tmp_path):
    from cmipget import adopt_directory

    path = tmp_path / "wrong.nc"
    path.write_bytes(b"wrong")
    urls = tmp_path / "urls.txt"
    urls.write_text("https://node.example.org/wrong.nc\n  checksum=sha-256=" + "a" * 64 + "\n")
    result = adopt_directory(tmp_path, urls_file=urls, layout="flat", compute_checksums=True)
    assert result.files_skipped == 0 and result.files_to_download == 1
    assert not (tmp_path / "manifest.json").exists()
    assert path.read_bytes() == b"wrong"


def test_adopt_from_external_local_root_records_size(tmp_path):

    from cmipget import adopt_directory

    pool = tmp_path / "pool"
    pool.mkdir()
    name = "tos_Oday_M1_historical_r1i1p1f1_gn_2000.nc"
    (pool / name).write_bytes(b"abc")
    sha = hashlib.sha256(b"abc").hexdigest()
    urls = tmp_path / "urls.txt"
    urls.write_text(f"https://node.example.org/{name}\n  checksum=sha256={sha}\n")
    out = tmp_path / "adopted"
    result = adopt_directory(out, urls_file=urls, local_roots=[str(pool)])
    assert result.files_reused_local == 1 and result.bytes_to_download == 0
    manifest = json.loads((out / "manifest.json").read_text())
    assert next(iter(manifest["files"].values()))["size_bytes"] == 3


async def test_skip_pool_readability_and_vanished_file(tmp_path):
    from cmipget import ValidationResult

    pool = tmp_path / "pool.nc"
    pool.write_bytes(DATA)
    saved = plan(tmp_path, 2)
    saved.files[0].status = "skip_local"
    saved.files[0].local_source_path = str(pool)
    saved.files[1].status = "skip_verified"
    saved.files_to_download = 0
    calls = []

    def check(path, variable):
        calls.append((path, variable))
        return ValidationResult("unavailable")

    report = await download_plan(saved, validator=check)
    assert calls == [(pool, "tos")]
    assert report.results[0].readability == "unavailable"
    assert report.results[1].error_type == "LocalFileChanged"
    assert report.failed == 1
    assert pool.read_bytes() == DATA
    assert diagnose(tmp_path)["states"] == {"CHECK_PENDING": 1, "BLOCKED": 1}


def test_volume_guards():
    from cmipget.core.space import _transfer_limits

    assert _transfer_limits(2**32, 2**30, 1, False) == (True, False)
    assert _transfer_limits(2**32, 2**30 + 1, 1, False) == (True, True)
    assert _transfer_limits(2**32, 0, 1, True) == (True, True)
    assert _transfer_limits(1024, 1024, None, False) == (False, False)
    with pytest.raises(ValueError):
        _transfer_limits(2**32, 0, float("nan"), False)


async def test_recheck_skipped_and_batch_snapshots(tmp_path, monkeypatch):
    import cmipget.transfer.scheduler as dl

    saved = plan(tmp_path, 64)
    saved.files_to_download = 0
    snapshots = []
    write = dl.write_manifest

    def snapshot(root, plan, results, index):
        snapshots.append(len(results))
        return write(root, plan, results, index)

    monkeypatch.setattr(dl, "write_manifest", snapshot)
    for item in saved.files:
        item.status = "skip_verified"
        (tmp_path / item.filename).write_bytes(DATA)
    await download_plan(saved)
    assert sum(snapshots) == 64 and len(snapshots) <= 8
    checked = repair_plan(tmp_path)
    (tmp_path / "0.nc").write_bytes(b"x" * len(DATA))
    report = await download_plan(checked)
    assert report.failed == 1
    assert not next(r for r in report.results if r.filename == "0.nc").sha256_verified
    assert diagnose(tmp_path)["states"]["VERIFIED"] == 63


async def test_skip_callback_sees_manifest(tmp_path):
    saved = plan(tmp_path, 2)
    saved.files_to_download = 0
    saved.files[0].status = "skip_verified"
    saved.files[1].status = "skip_local"
    saved.files[1].local_source_path = str(tmp_path / "pool.nc")
    (tmp_path / "0.nc").write_bytes(DATA)
    (tmp_path / "pool.nc").write_bytes(DATA)
    seen = []

    def done(result):
        files = json.loads((tmp_path / "manifest.json").read_text())["files"]
        assert result.filename in files
        seen.append(result.filename)

    await download_plan(saved, on_file_complete=done)
    assert sorted(seen) == ["0.nc", "pool.nc"]


async def test_restart_reuses_only_matching_bytes(tmp_path):
    p = plan(tmp_path, 2)
    (tmp_path / "0.nc").write_bytes(DATA)
    (tmp_path / "1.nc").write_bytes(b"x" * len(DATA))
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, content=DATA)

    progress = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await download_plan(
            p, http_client=client, on_progress=lambda *args: progress.append(args[2])
        )
    assert report.skipped == report.downloaded == 1 and seen == ["/1.nc"]
    assert report.total_bytes_downloaded == len(DATA) and progress[-1] == 2 * len(DATA)


async def test_reuse_and_verification_counts(tmp_path):
    from cmipget import verify_manifest
    from cmipget.output.report import report

    (tmp_path / "0.nc").write_bytes(DATA)
    result = await download_plan(plan(tmp_path))
    assert result.skipped == 1 and result.results[0].url_used is None
    path = tmp_path / "manifest.json"
    doc = json.loads(path.read_text())
    entry = doc["files"]["0.nc"]
    assert entry["source"] == "local_reuse"
    assert entry["recorded_at"] is entry["url_used"] is None
    assert report(tmp_path)["records"][0]["host"] is None
    entry.update(
        source="stac",
        url_used="https://actual.example.org/0.nc",
        recorded_at="2026-01-01",
        readability="unavailable",
    )
    path.write_text(json.dumps(doc))
    await download_plan(plan(tmp_path))
    after = json.loads(path.read_text())["files"]["0.nc"]
    for field in ("source", "url_used", "recorded_at", "readability"):
        assert after[field] == entry[field]
    sizes = verify_manifest(tmp_path, size_only=True)
    assert sizes.size_ok == 1 and sizes.ok == 0
    assert verify_manifest(tmp_path).checks_pending == 1
    entry.pop("sha256")
    path.write_text(json.dumps(doc))
    checks = verify_manifest(tmp_path)
    summary = report(tmp_path)["summary"]
    assert checks.no_checksum == summary["no_checksum"] == 1
    assert checks.ok == summary["verified"] == 0
    assert checks.checks_pending == summary["checks_pending"] == 1
    assert summary["status"] == "review"


@pytest.mark.parametrize(
    "free,ok", [(1024, False), (100 * 1024**2, False), (100 * 1024**2 + 1, True)]
)
def test_adopt_unknown_size_disk_reserve(tmp_path, monkeypatch, free, ok):
    from cmipget import adopt_directory

    monkeypatch.setattr("cmipget.planning.planner._free_disk_bytes", lambda _: free)
    urls = tmp_path / "urls"
    urls.write_text("https://node.example.org/tas.nc\n")
    p = adopt_directory(tmp_path, urls_file=urls)
    assert p.files_to_download == 1 and p.bytes_to_download == 0 and p.disk_ok is ok
    assert any("unknown size_bytes" in n for n in p.notices)
    (tmp_path / "tas.nc").write_bytes(DATA)
    local = adopt_directory(tmp_path, urls_file=urls)
    assert local.files_to_download == 0 and local.disk_ok
    assert not any("unknown size_bytes" in n for n in local.notices)


@pytest.mark.parametrize("compute", [False, True])
def test_adopt_keeps_trusted_identity_and_rejects_changed_bytes(tmp_path, compute):
    from cmipget import adopt_directory, verify_manifest

    path = tmp_path / "tas.nc"
    path.write_bytes(DATA)
    manifest = tmp_path / "manifest.json"
    entry = dict(
        filename=path.name,
        project="cmip7",
        dataset_id="original",
        source="stac",
        sha256=hashlib.sha256(DATA).hexdigest(),
        size_bytes=len(DATA),
        dataset_version="v20260101",
        pid="original-pid",
    )
    manifest.write_text(json.dumps({"files": {path.name: entry}}))
    result = adopt_directory(tmp_path, compute_checksums=compute)
    assert result.files[0].project == "cmip7"
    assert result.files[0].sha256 == entry["sha256"]
    after = json.loads(manifest.read_text())["files"][path.name]
    assert all(after[k] == v for k, v in entry.items())
    before = manifest.read_bytes()
    path.write_bytes(b"x" * len(DATA))
    with pytest.raises(ValueError, match="SHA-256 conflicts"):
        adopt_directory(tmp_path, compute_checksums=compute)
    assert manifest.read_bytes() == before
    assert verify_manifest(tmp_path).failed == 1


def test_adopt_same_name_and_busy_directory(tmp_path):
    from cmipget import adopt_directory
    from cmipget.jobs.journal import writer_lock

    for d in ("a", "b"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "tas.nc").write_bytes(d.encode())
    manifest = tmp_path / "manifest.json"
    with writer_lock(tmp_path), pytest.raises(ValueError, match="busy"):
        adopt_directory(tmp_path)
    assert not manifest.exists()
    p = adopt_directory(tmp_path, compute_checksums=True)
    assert p.files_skipped == p.total_files == 2
    files = json.loads(manifest.read_text())["files"]
    assert set(files) == {"a/tas.nc", "b/tas.nc"}
    assert all(f["checksum_origin"] == "local" for f in files.values())
    urls = tmp_path / "urls.txt"
    urls.write_text("https://node.example.org/tas.nc\n")
    with pytest.raises(ValueError, match="Ambiguous URL target"):
        adopt_directory(tmp_path, urls_file=urls)
    manifest.write_text("invalid")
    with pytest.raises(ValueError, match="unreadable"):
        adopt_directory(tmp_path)
    assert manifest.read_text() == "invalid"


async def test_callback_batch_published_before_notification(tmp_path, monkeypatch):
    from cmipget.transfer import scheduler

    request = plan(tmp_path, 100)
    writes = []
    seen = []
    original = scheduler.write_manifest

    def write(*args):
        writes.append(len(args[2]))
        return original(*args)

    monkeypatch.setattr(scheduler, "write_manifest", write)

    async def done(result):
        assert result.filename in json.loads((tmp_path / "manifest.json").read_text())["files"]
        seen.append(result.filename)

    for item in request.files:
        (tmp_path / item.filename).write_bytes(DATA)
        item.status = "skip_verified"
    await download_plan(request, on_file_complete=done)
    assert len(set(seen)) == len(seen) == sum(writes) == 100
    assert len(writes) < 20
