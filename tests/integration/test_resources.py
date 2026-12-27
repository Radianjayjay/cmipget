import hashlib
import json

import httpx
import pytest

from cmipget import DownloadConfig, download_plan
from cmipget.jobs.journal import Journal
from cmipget.transfer import segmented
from cmipget.transfer.ranges import RangeFile
from cmipget.validation import manifest
from cmipget.web.api import snapshot
from tests.fixtures.plans import DATA, plan


def test_manifest_cache_retains_only_latest_snapshot(tmp_path, monkeypatch):
    cache = {}
    monkeypatch.setattr(manifest, "_MANIFEST_CACHE", cache)
    target = tmp_path / "manifest.json"
    for generation in range(5):
        entry = {"file.nc": {"size_bytes": generation}}
        pending = tmp_path / "new.json"
        pending.write_text(json.dumps({"files": entry}))
        pending.replace(target)
        loaded = manifest._load_entries(target)
        assert loaded == entry
        loaded["file.nc"]["size_bytes"] = -1
        assert manifest._load_entries(target) == entry
        assert len(cache) == 1


async def test_fresh_digest_and_resume_check(tmp_path, monkeypatch):
    from cmipget.transfer import http

    reads = []
    original = http.compute_sha256

    def count(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(http, "compute_sha256", count)

    def serve(req):
        if "range" in req.headers:
            return httpx.Response(
                206,
                headers={"Content-Range": f"bytes 500-{len(DATA) - 1}/{len(DATA)}"},
                content=DATA[500:],
            )
        return httpx.Response(200, content=DATA)

    (tmp_path / "1.nc.part").write_bytes(DATA[:500])
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        result = await download_plan(plan(tmp_path, 2), http_client=client)
    assert result.downloaded == 2 and sorted(reads) == [
        tmp_path / "0.nc.part",
        tmp_path / "1.nc.part",
    ]


@pytest.mark.parametrize("corrupt", [True, False])
async def test_direct_range_resume(tmp_path, monkeypatch, corrupt):
    monkeypatch.setattr(segmented, "_DIRECT_MIN", 1)
    dest = tmp_path / "0.nc"
    half = len(DATA) // 2
    item = plan(tmp_path).files[0]
    direct = RangeFile(dest, len(DATA), hashlib.sha256(DATA).hexdigest(), 2)
    with direct.path.open("r+b") as fh:
        fh.write(b"!" * half if corrupt else DATA[:half])
        fh.write(DATA[half : half + 10])
    direct.save(0, half)
    direct.save(1, 10)
    requests = []

    def serve(req):
        a, b = map(int, req.headers["range"][6:].split("-"))
        requests.append((a, b))
        return httpx.Response(
            206, headers={"Content-Range": f"bytes {a}-{b}/{len(DATA)}"}, content=DATA[a : b + 1]
        )

    cfg = DownloadConfig(segment_count=4, max_retries=0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:

        async def fetch():
            return await segmented._download_segmented(
                client, item.urls[0], item, dest, cfg, None, already_probed=True
            )

        if corrupt:
            with pytest.raises(segmented._ChecksumError):
                await fetch()
            assert not dest.exists()
        else:
            part, n, _ = await fetch()
            assert part.read_bytes() == DATA and n == half - 10
    assert requests == [(half + 10, len(DATA) - 1)]
    assert not direct.table.exists() and not direct.path.exists()


def test_dashboard_pages_and_invalidation(tmp_path, monkeypatch):
    monkeypatch.setattr("cmipget.web.api.time.time", lambda: 1800000000.0)
    p = plan(tmp_path, 201)
    j = Journal(tmp_path, p)
    try:
        j.mark(p.files[-1], "BLOCKED", error="timeout", host="mirror")
        first = snapshot(tmp_path, "", 0, 0)
        assert len(first["data"]["files"]) == 100
        last = snapshot(tmp_path, "", first["offset"], 2, first["revision"])
        assert len(last["data"]["files"]) == 1
        assert last["data"]["file_count"] == 201 and last["data"]["errors"] == {"timeout": 1}
        assert last["data"]["host_counts"] == {"mirror": 1}
        assert len(json.dumps(snapshot(tmp_path, "", last["offset"], 2, last["revision"]))) < 100
        j.mark(p.files[0], "BLOCKED", error="timeout")
        changed = snapshot(tmp_path, "", last["offset"], 2, last["revision"])
        assert changed["data"]["errors"] == {"timeout": 2}
    finally:
        j.close()


async def test_direct_partial_survives_network_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(segmented, "_DIRECT_MIN", 1)
    dest = tmp_path / "0.nc"
    item = plan(tmp_path).files[0]
    half = len(DATA) // 2
    attempts = []

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield DATA[:321]
            raise httpx.ReadError("disconnected")

    def serve(req):
        a, b = map(int, req.headers["range"][6:].split("-"))
        attempts.append(a)
        headers = {"Content-Range": f"bytes {a}-{b}/{len(DATA)}"}
        if a == 0:
            return httpx.Response(206, headers=headers, stream=Broken())
        return httpx.Response(206, headers=headers, content=DATA[a : b + 1])

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:

        async def fetch():
            return await segmented._download_segmented(
                client,
                item.urls[0],
                item,
                dest,
                DownloadConfig(segment_count=2, max_retries=0),
                None,
                already_probed=True,
            )

        with pytest.raises(segmented._SegmentFailedError):
            await fetch()
        assert not dest.exists()
        direct = RangeFile(dest, len(DATA), item.sha256, 2)
        assert direct.offset(0, half) == 321
        part, _, _ = await fetch()
        assert part.read_bytes() == DATA and 321 in attempts and attempts.count(0) == 1


def test_direct_does_not_overwrite_unrelated_files(tmp_path):
    dest = tmp_path / "test.nc"
    for name in ("test.nc.part.ranges", "test.nc.part.ranges.map"):
        other = tmp_path / name
        other.write_bytes(b"private data")
        with pytest.raises((ValueError, FileExistsError)):
            RangeFile(dest, 100, "a" * 64, 2)
        assert other.read_bytes() == b"private data"
        other.unlink()


async def test_fresh_file_modified_after_first_write(tmp_path):
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield DATA[:6144]
            with (tmp_path / "0.nc.part").open("r+b") as fh:
                fh.write(b"!")
            yield DATA[6144:]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=Stream()))
    ) as client:
        cfg = DownloadConfig(max_retries=0, recovery_rounds=0, solr_fallback=False)
        result = await download_plan(plan(tmp_path), cfg, http_client=client)
    assert result.failed == 1 and not result.results[0].sha256_verified
    assert not (tmp_path / "0.nc").exists()


def test_damaged_map_and_replaced_partial_are_preserved(tmp_path):
    dest = tmp_path / "0.nc"
    original = RangeFile(dest, 100, "a" * 64, 2)
    other = tmp_path / "other"
    other.write_bytes(b"x" * 100)
    other.replace(original.path)
    for damaged in (False, True):
        if damaged:
            original.table.write_bytes(b"cmipget ranges 2 damaged")
        before = original.table.read_bytes()
        with pytest.raises(ValueError):
            RangeFile(dest, 100, "a" * 64, 4)
        RangeFile.cleanup(dest, 100, "a" * 64)
        assert original.path.read_bytes() == b"x" * 100 and original.table.read_bytes() == before


@pytest.mark.parametrize("segmented_mode", [True, False])
async def test_verified_fallback_cleans_range_pair(tmp_path, segmented_mode):
    p = plan(tmp_path)
    dest = tmp_path / "0.nc"
    direct = RangeFile(dest, len(DATA), p.files[0].sha256, 2)

    def serve(req):
        assert direct.path.exists()
        return httpx.Response(200, content=DATA)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        cfg = DownloadConfig(segmented=segmented_mode, segment_min_bytes=1)
        r = await download_plan(p, cfg, http_client=client)
    assert r.downloaded == 1 and dest.read_bytes() == DATA
    assert not direct.path.exists() and not direct.table.exists()


async def test_waiter_observes_new_cooldown():
    import asyncio

    from cmipget.transfer.bandwidth import _Budget
    from cmipget.transfer.errors import _Cooling

    budget = _Budget(asyncio.Semaphore(1))

    async def queued():
        async with budget.slot():
            pytest.fail("sent a request during cooldown")

    with pytest.raises(httpx.HTTPStatusError):
        async with budget.slot():
            pending = asyncio.create_task(queued())
            await asyncio.sleep(0)
            httpx.Response(
                429,
                headers={"Retry-After": "120"},
                request=httpx.Request("GET", "https://demo.example"),
            ).raise_for_status()
    with pytest.raises(_Cooling):
        await pending
    assert budget.active == 0


async def test_hash_cancel_between_blocks(tmp_path):
    import asyncio

    from cmipget.validation.checksum import compute_sha256

    path = tmp_path / "file"
    path.write_bytes(DATA)
    checks = iter([False, True])
    with pytest.raises(asyncio.CancelledError):
        compute_sha256(path, 1024, cancelled=lambda: next(checks))


async def test_lone_event_and_home_snapshot(tmp_path, monkeypatch):
    import asyncio

    from cmipget.web.api import replay

    p = plan(tmp_path)
    journal = Journal(tmp_path, p)
    try:
        journal.mark(p.files[0], "DOWNLOADING")
        await asyncio.sleep(1.1)
        assert replay(tmp_path, 0)[0][0]["event"] == "DOWNLOADING"
        monkeypatch.setattr(
            "cmipget.web.api._diagnose", lambda *a, **kw: pytest.fail("read directory on home")
        )
        data = snapshot(tmp_path, "", 0, 0, summary=True)
        assert data["data"] is None
        unchanged = snapshot(tmp_path, "", 0, 0, data["revision"], summary=True)
        assert unchanged["unchanged"] is True and isinstance(unchanged["server_time"], int)
    finally:
        journal.close()


def test_home_totals_include_older_jobs(tmp_path, monkeypatch):
    from cmipget.models import JobRecord

    jobs = [
        JobRecord(
            job_id=str(i),
            status=status,
            output_dir=str(tmp_path),
            total_files=1,
            created_at="2026-01-01",
            updated_at="2026-01-01",
            plan_path="plan.json",
            session_bps=32,
        )
        for i, status in enumerate(["completed"] * 5 + ["failed", "running"])
    ]
    monkeypatch.setattr("cmipget.web.api.list_jobs", lambda **kwargs: jobs)
    home = snapshot(tmp_path, "", 0, 0, home=True)
    assert len(home["jobs"]) == 5
    assert home["totals"] == dict(active=1, done=5, issues=1, rate=32)
    jobs[-1].status = "paused"
    changed = snapshot(tmp_path, "", 0, 0, home["revision"], home=True)
    assert changed["totals"]["rate"] == 0
    assert len(snapshot(tmp_path, "", 0, 0, summary=True)["jobs"]) == 7
