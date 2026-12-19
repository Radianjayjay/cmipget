import asyncio
import hashlib
import json
import sys

import httpx
import pytest
from typer.testing import CliRunner

from cmipget import (
    DownloadConfig,
    DownloadPlan,
    PlannedFile,
    Query,
    diagnose,
    download_plan,
    make_command_validator,
    repair_plan,
    scientific_audit,
)
from cmipget.cli import app
from cmipget.dashboard import render
from cmipget.downloader import _Budget
from cmipget.mcp_server import diagnose_download, repair_download
from cmipget.recovery import journal_path

DATA = b"climate data" * 1024


def plan(root, n=1):
    files = [
        PlannedFile(
            project="cmip6",
            dataset_id="ds",
            filename=f"{i}.nc",
            dest_path=str(root / f"{i}.nc"),
            size_bytes=len(DATA),
            variable_id="tos",
            sha256=hashlib.sha256(DATA).hexdigest(),
            urls=[f"https://node.example.org/{i}.nc"],
        )
        for i in range(n)
    ]
    return DownloadPlan(
        query=Query(project="cmip6"),
        output_dir=str(root),
        layout="flat",
        total_files=n,
        files_to_download=n,
        files_skipped=0,
        total_bytes=n * len(DATA),
        bytes_to_download=n * len(DATA),
        free_disk_bytes=10**9,
        disk_ok=True,
        exceeds_limit=False,
        files=files,
    )


async def test_repair_meter_and_json(tmp_path):
    def handler(req):
        if req.url.path == "/1.nc":
            raise httpx.ReadTimeout("")
        assert req.headers["range"] == "bytes=500-"
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes 500-{len(DATA) - 1}/{len(DATA)}"},
            content=DATA[500:],
        )

    (tmp_path / "0.nc.part").write_bytes(DATA[:500])
    cfg = DownloadConfig(max_retries=0, solr_fallback=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await download_plan(plan(tmp_path, 2), cfg, http_client=client)
    assert report.total_bytes_downloaded == len(DATA) - 500
    assert report.results[0].reused_bytes == 500
    assert "ReadTimeout" in report.results[1].error
    assert (await diagnose_download(str(tmp_path)))["states"] == {"VERIFIED": 1, "BLOCKED": 1}
    events = journal_path(tmp_path).with_name("events.jsonl").read_text()
    assert '"error_type": "ReadTimeout"' in events
    assert (await repair_download(str(tmp_path)))["plan"]["files_to_download"] == 1
    assert repair_plan(tmp_path, 0).exceeds_limit
    (tmp_path / "0.nc").write_bytes(b"x" * len(DATA))
    new = repair_plan(tmp_path)
    assert new.files_to_download == 2
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=DATA))
    ) as client:
        assert (await download_plan(new, cfg, http_client=client)).downloaded == 2
    assert repair_plan(tmp_path).files_to_download == 0
    runner = CliRunner()
    assert json.loads(runner.invoke(app, ["dashboard", str(tmp_path), "--json"]).stdout)[
        "states"
    ] == {"VERIFIED": 2}
    assert runner.invoke(app, ["repair", str(tmp_path), "--dry-run", "--json"]).exit_code == 0
    data = diagnose(tmp_path)
    data["files"][0]["filename"] = "<script>alert(1)</script>"
    assert "<script>" not in render(data)
    assert runner.invoke(
        app, ["dashboard", str(tmp_path), "--html", str(tmp_path / "0.nc")]
    ).exit_code
    assert (tmp_path / "0.nc").read_bytes() == DATA


async def test_automatic_retry_releases_slot(tmp_path, monkeypatch):
    calls = []
    sleep = asyncio.sleep

    async def fast(delay):
        if delay >= 60:
            assert diagnose(tmp_path)["states"]["RETRY_WAIT"] == 1
            await sleep(0.02)
        else:
            await sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", fast)

    def handler(req):
        calls.append(req.url.path)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=DATA)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await download_plan(
            plan(tmp_path, 2),
            DownloadConfig(concurrency=1, max_retries=0, recovery_rounds=1, solr_fallback=False),
            http_client=client,
        )
    assert calls == ["/0.nc", "/1.nc", "/0.nc"]
    assert report.downloaded == 2


async def test_cancel_wait_and_reopen(tmp_path):
    stop = asyncio.Event()

    def handler(req):
        return httpx.Response(429, headers={"Retry-After": "300"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(
            download_plan(
                plan(tmp_path),
                DownloadConfig(recovery_rounds=1, solr_fallback=False),
                http_client=client,
                cancel_event=stop,
            )
        )
        for _ in range(100):
            await asyncio.sleep(0.01)
            if journal_path(tmp_path).exists() and "RETRY_WAIT" in diagnose(tmp_path)["states"]:
                break
        assert diagnose(tmp_path)["files"][0]["error"] == "HTTP_429"
        stop.set()
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await asyncio.wait_for(task, 2)
    assert repair_plan(tmp_path).files_to_download == 1


async def test_blocks_and_adaptive_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("cmipget.downloader._BLOCK_SIZE", 1024)
    ranges = []

    def handler(req):
        a, b = map(int, req.headers["range"][6:].split("-"))
        ranges.append((a, b))
        return httpx.Response(
            206, headers={"Content-Range": f"bytes {a}-{b}/{len(DATA)}"}, content=DATA[a : b + 1]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await download_plan(
            plan(tmp_path),
            DownloadConfig(
                segmented=True, segment_count=2, segment_min_bytes=1, solr_fallback=False
            ),
            http_client=client,
        )
    assert len(ranges) == 13 and (tmp_path / "0.nc").read_bytes() == DATA
    limit = _Budget()
    with pytest.raises(httpx.ReadTimeout):
        async with limit.slot():
            raise httpx.ReadTimeout("")
    assert limit.limit == 2
    for _ in range(2):
        async with limit.slot():
            pass
    assert limit.limit == 3


def test_command_timeout_unavailable(tmp_path):
    check = make_command_validator(
        f'"{sys.executable}" -c "import time;time.sleep(1)"', timeout=0.02
    )
    assert check(tmp_path, None).status == "unavailable"


@pytest.mark.parametrize("calendar", ["360_day", "noleap", "gregorian"])
@pytest.mark.parametrize(
    "experiments",
    [("historical", "ssp126"), ("historical", "scen7-m"), ("esm-hist", "esm-scen7-h-AQ")],
)
def test_science(tmp_path, calendar, experiments):
    nc = pytest.importorskip("netCDF4")
    files = {}
    for i, experiment in enumerate(experiments):
        name = f"{i}.nc"
        files[name] = {"variable_id": "tos"}
        with nc.Dataset(tmp_path / name, "w") as ds:
            ds.source_id = "M1"
            ds.experiment_id = experiment
            ds.frequency = "day"
            ds.createDimension("cell", 3)
            ds.createDimension("time", 2)
            t = ds.createVariable("time", "i4", ("time",))
            t.calendar = calendar
            t.units = "days since 2000-02-28"
            t[:] = [i * 2, i * 2 + 1]
            ds.createVariable("nav_lat", "f4", ("cell",))[:] = [1, 2, 3]
            ds.createVariable("foo", "f4", ("cell",)).standard_name = "longitude"
            v = ds.createVariable("tos", "f4", ("time", "cell"))
            v.units = "K"
            v[:] = 1
    (tmp_path / "manifest.json").write_text(json.dumps({"files": files}))
    assert scientific_audit(tmp_path)["status"] == "ok"
    with nc.Dataset(tmp_path / "1.nc", "a") as ds:
        ds["time"][:] = [3, 4]
    result = scientific_audit(tmp_path)
    assert result["status"] == "review"
    assert "gap" in result["files"][1]["issues"][0]
    assert "daily gap" in render(result)
    with nc.Dataset(tmp_path / "1.nc", "a") as ds:
        ds["time"][:] = [1, 2]
    assert "overlap" in scientific_audit(tmp_path)["files"][1]["issues"][0]


async def test_only_one_writer_and_cancelled_state(tmp_path, monkeypatch):
    from cmipget.diagnostics import doctor

    entered = asyncio.Event()

    async def handler(req):
        entered.set()
        await asyncio.Event().wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(download_plan(plan(tmp_path), http_client=client))
        await asyncio.wait_for(entered.wait(), 3)
        assert diagnose(tmp_path)["streams"][0]["host"] == "node.example.org"
        with pytest.raises(RuntimeError, match="Cannot lock transfer queue"):
            await download_plan(plan(tmp_path), http_client=client)
        with monkeypatch.context() as env:
            env.setenv("CMIPGET_JOBS_DIR", str(tmp_path / "another-store"))
            assert (await doctor(tmp_path, offline=True))["writer_busy"]
            with pytest.raises(RuntimeError, match="Cannot lock transfer queue"):
                await download_plan(plan(tmp_path), http_client=client)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not (await doctor(tmp_path, offline=True))["writer_busy"]
    assert diagnose(tmp_path)["states"] == {"INTERRUPTED": 1}
    assert not diagnose(tmp_path)["streams"]


async def test_replica_request_cache_and_identity():
    from cmipget.stac import ESGFStacClient

    requests = []

    def handler(req):
        requests.append(req.url)
        return httpx.Response(
            200,
            json={
                "id": "ds",
                "properties": {},
                "assets": {
                    "a.nc": {"href": "https://test.example.org/a.nc", "file:size": 7},
                    "b.nc": {"href": "https://test.example.org/b.nc", "file:size": 8},
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        stac = ESGFStacClient(http_client=client, node="west")
        assert await stac.lookup_replica_urls("cmip6", "ds", "a.nc", expected_size=7)
        assert not await stac.lookup_replica_urls("cmip6", "ds", "b.nc", expected_size=7)
        assert len(requests) == 1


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
    import hashlib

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


def test_science_external_local_root(tmp_path):
    nc = pytest.importorskip("netCDF4")
    pool = tmp_path / "pool"
    pool.mkdir()
    name = "tos.nc"
    with nc.Dataset(pool / name, "w") as ds:
        ds.source_id = "M1"
        ds.experiment_id = "historical"
        ds.frequency = "day"
        ds.createDimension("cell", 2)
        ds.createDimension("time", 2)
        t = ds.createVariable("time", "i4", ("time",))
        t.units = "days since 2000-01-01"
        t[:] = [0, 1]
        ds.createVariable("lat", "f4", ("cell",))[:] = [1, 2]
        ds.createVariable("lon", "f4", ("cell",))[:] = [3, 4]
        v = ds.createVariable("tos", "f4", ("time", "cell"))
        v.units = "K"
        v[:] = 1
    out = tmp_path / "private"
    out.mkdir()
    (out / "manifest.json").write_text(
        json.dumps({"files": {str(pool / name): {"variable_id": "tos"}}})
    )
    with pytest.raises(ValueError, match="Outside"):
        scientific_audit(out)
    assert scientific_audit(out, local_roots=[str(pool)])["status"] == "ok"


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
    from cmipget.planner import _transfer_limits

    assert _transfer_limits(2**32, 2**30, 1, False) == (True, False)
    assert _transfer_limits(2**32, 2**30 + 1, 1, False) == (True, True)
    assert _transfer_limits(2**32, 0, 1, True) == (True, True)
    assert _transfer_limits(1024, 1024, None, False) == (False, False)
    with pytest.raises(ValueError):
        _transfer_limits(2**32, 0, float("nan"), False)


async def test_recheck_skipped_and_batch_snapshots(tmp_path, monkeypatch):
    import cmipget.downloader as dl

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


@pytest.mark.parametrize("suffix", [".part", ".part.0-6143.seg"])
async def test_no_checksum_restarts_unknown_version(tmp_path, suffix):
    saved = plan(tmp_path)
    saved.files[0].sha256 = None
    (tmp_path / ("0.nc" + suffix)).write_bytes(b"x" * (len(DATA) // 2))

    def serve(req):
        assert "range" not in req.headers
        return httpx.Response(200, content=DATA)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        cfg = DownloadConfig(segmented=True, segment_min_bytes=1, segment_count=2)
        assert (await download_plan(saved, cfg, http_client=client)).downloaded == 1
    assert (tmp_path / "0.nc").read_bytes() == DATA


@pytest.mark.parametrize("name", ["0.nc", "subset.nc"])
async def test_repair_preserves_processed_output(tmp_path, name):
    class Trim:
        async def process(self, path, item):
            dest = path.rename(tmp_path / name)
            dest.write_bytes(b"trim")
            return dest

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=DATA))
    ) as client:
        await download_plan(plan(tmp_path), post_processor=Trim(), http_client=client)
        for _ in range(2):
            assert (await download_plan(repair_plan(tmp_path), http_client=client)).skipped == 1
    assert (tmp_path / name).read_bytes() == b"trim"
    (tmp_path / name).write_bytes(b"oops")
    with pytest.raises(ValueError, match="manual recovery"):
        repair_plan(tmp_path)


async def test_merge_cancellation_holds_lease(tmp_path, monkeypatch):
    import threading

    import cmipget.downloader as dl

    entered = threading.Event()
    release = threading.Event()
    merge = dl._merge_and_hash_segments

    def paused(*args):
        entered.set()
        assert release.wait(5)
        return merge(*args)

    def serve(req):
        a, b = map(int, req.headers["range"][6:].split("-"))
        return httpx.Response(
            206, headers={"Content-Range": f"bytes {a}-{b}/{len(DATA)}"}, content=DATA[a : b + 1]
        )

    monkeypatch.setattr(dl, "_merge_and_hash_segments", paused)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        cfg = DownloadConfig(segmented=True, segment_min_bytes=1, segment_count=2)
        task = asyncio.create_task(download_plan(plan(tmp_path), cfg, http_client=client))
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        try:
            await asyncio.sleep(0.05)
            assert not task.done()
            with pytest.raises(RuntimeError, match="Cannot lock"):
                dl.Journal(tmp_path, plan(tmp_path))
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert (tmp_path / "0.nc.part").read_bytes() == DATA


def test_orphaned_queue(tmp_path):
    from cmipget.recovery import Journal

    saved = plan(tmp_path)
    journal = Journal(tmp_path, saved)
    journal.mark(saved.files[0], "DOWNLOADING", active=500)
    assert diagnose(tmp_path)["states"] == {"DOWNLOADING": 1}
    journal.db.close()
    journal.lease.close()
    data = diagnose(tmp_path)
    assert data["states"] == {"INTERRUPTED": 1}
    assert data["bytes"]["received"] == 500


async def test_repair_keeps_external_check_pending(tmp_path):
    from cmipget import ValidationResult

    cfg = DownloadConfig(validate_cmd="missing-cmipget-reader {path}")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=DATA))
    ) as client:
        await download_plan(plan(tmp_path), cfg, http_client=client)
    await download_plan(repair_plan(tmp_path), DownloadConfig(validate_netcdf=True))
    assert diagnose(tmp_path)["states"] == {"CHECK_PENDING": 1}
    await download_plan(repair_plan(tmp_path), validator=lambda *_: ValidationResult("ok"))
    assert diagnose(tmp_path)["states"] == {"VERIFIED": 1}
    assert "CHECK_PENDING" not in repair_plan(tmp_path).notices


async def test_background_repair_rechecks_before_transfer(tmp_path, monkeypatch):
    import cmipget.planner as planner

    saved = plan(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=DATA))
    ) as client:
        await download_plan(saved, http_client=client)
    (tmp_path / "0.nc").write_bytes(b"x" * len(DATA))
    with monkeypatch.context() as m:
        m.setattr(planner, "compute_sha256", lambda *_: pytest.fail("foreground hash"))
        preview = repair_plan(tmp_path, 0, defer_checks=True)
        assert not preview.exceeds_limit and preview.deferred_repair
        assert (await repair_download(str(tmp_path)))["plan"]["deferred_repair"]
    with pytest.raises(ValueError, match="confirmation_required"):
        await download_plan(DownloadPlan.model_validate_json(preview.model_dump_json()))


async def test_legacy_repair_refuses_conflicting_manifest(tmp_path):
    import sqlite3

    saved = plan(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=DATA))
    ) as client:
        await download_plan(saved, http_client=client)
    item = saved.files[0].model_dump(exclude={"processed_path"})
    item["sha256"] = "a" * 64
    db = sqlite3.connect(journal_path(tmp_path))
    with db:
        db.execute("UPDATE files SET item=?", (json.dumps(item),))
    db.close()
    with pytest.raises(ValueError, match="checksums disagree"):
        repair_plan(tmp_path)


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


async def test_keep_segments_on_transient_range_failure(tmp_path):
    p = plan(tmp_path)
    half = len(DATA) // 2
    saved = tmp_path / f"0.nc.part.0-{half - 1}.seg"
    saved.write_bytes(DATA[:half])

    def handler(req):
        assert req.headers["range"] == f"bytes={half}-{len(DATA) - 1}"
        return httpx.Response(200, content=DATA)

    cfg = DownloadConfig(
        segmented=True,
        segment_min_bytes=1,
        segment_count=2,
        max_retries=0,
        fallback_node_lookup=False,
        solr_fallback=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await download_plan(p, cfg, http_client=client)
    assert report.failed == 1 and saved.read_bytes() == DATA[:half]


def test_reconcile_nested_manifests_and_single_json(tmp_path, monkeypatch):
    p = plan(tmp_path, 2)
    frozen = tmp_path / "plan.json"
    frozen.write_text(p.model_dump_json())
    roots = []
    for f in p.files:
        root = tmp_path / f.filename
        roots.append(str(root))
        (root / "cmip6").mkdir(parents=True)
        (root / "cmip6" / f.filename).write_bytes(DATA)
        (root / "manifest.json").write_text(
            json.dumps({"files": {"cmip6/" + f.filename: f.model_dump()}})
        )
    args = ["reconcile", "--plan", str(frozen), "--json"]
    runner = CliRunner()
    result = runner.invoke(app, args + roots)
    assert result.exit_code == 0 and json.loads(result.stdout)["verified"] == 2
    frozen.write_text(
        json.dumps({"plan_id": "a" * 64, "approved": False, "plan": p.model_dump(mode="json")})
    )
    assert json.loads(runner.invoke(app, args + roots).stdout)["verified"] == 2
    partial = runner.invoke(app, args + roots[:1])
    assert partial.exit_code == 1 and json.loads(partial.stdout)["missing"] == ["1.nc"]
    (tmp_path / "1.nc" / "cmip6" / "1.nc").write_bytes(b"x" * len(DATA))
    assert json.loads(runner.invoke(app, args + roots).stdout)["verified"] == 1
    monkeypatch.setattr("cmipget.cli.scientific_audit", lambda *a, **kw: {"status": "review"})
    review = runner.invoke(app, ["audit", roots[0], "--scientific", "--json"])
    assert review.exit_code == 1 and json.loads(review.stdout) == {"status": "review"}


def test_csv_idm_batches(tmp_path):
    import csv

    from cmipget import export_plan

    p = plan(tmp_path, 101)
    paths = export_plan(p, "idm", tmp_path / "links.txt").splitlines()
    assert len(paths) == 4
    assert len((tmp_path / "links-001.txt").read_text().splitlines()) == 100
    with (tmp_path / "links-002.txt.csv").open() as f:
        row = next(csv.DictReader(f))
    assert row["sha256"] == p.files[-1].sha256 and row["dest_path"] == p.files[-1].dest_path
    with pytest.raises(ValueError):
        export_plan(p, "idm", tmp_path / "links.txt")


async def test_requirements_rows_and_guard(tmp_path, monkeypatch):
    from cmipget import (
        CMIPClient,
        DatasetRecord,
        FileAsset,
        SearchResult,
        export_plan,
        read_requirements,
    )

    path = tmp_path / "needs.csv"
    path.write_text(
        "project,model,member,experiment,variable,frequency,years\n"
        "cmip6,M,r1,historical,tos,day,2000\n"
        "cmip6,N,r2,ssp245,sos,day,2050\n"
        "cmip6,X,r3,ssp585,tas,day,2050\n"
    )
    calls = []

    async def search(self, q):
        calls.append((q.source_id[0], q.variable_id[0], q.solr_search))
        if q.source_id == ["X"]:
            raise httpx.ReadTimeout("offline")
        ds = DatasetRecord(
            project=q.project,
            id="one",
            source_id="M",
            experiment_id="historical",
            variant_label="r1",
            variable_id="tos",
            frequency="day",
            files=[
                FileAsset(
                    filename="one.nc",
                    href="https://example.org/one.nc",
                    size_bytes=25,
                    start_year=1998,
                    end_year=2002,
                )
            ],
        )
        hits = [ds] if q.source_id == ["M"] else []
        return SearchResult(query=q, total_matched=len(hits), returned=len(hits), datasets=hits)

    monkeypatch.setattr(CMIPClient, "search", search)
    p = await CMIPClient().plan(Query(requirements=read_requirements(path)), tmp_path)
    assert [c["status"] for c in p.coverage] == ["ok", "zero", "error"]
    assert ("N", "sos", True) in calls and p.total_files == 1
    assert p.download_health == {"example.org": "unknown"}
    assert p.query.project == "cmip6" and p.files[0].replica_count == 1
    with pytest.raises(ValueError, match="coverage"):
        export_plan(p, "csv")
    with pytest.raises(ValueError, match="coverage"):
        await download_plan(p)
    path.write_text("model,model,variable,frequency\nM,M,tos,day\n")
    with pytest.raises(ValueError):
        read_requirements(path)


async def test_stalled_headers_release_connection_and_resume(tmp_path):
    calls = 0

    async def handler(req):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(10)
        assert req.headers["range"] == "bytes=100-"
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes 100-{len(DATA) - 1}/{len(DATA)}"},
            content=DATA[100:],
        )

    (tmp_path / "0.nc.part").write_bytes(DATA[:100])
    cfg = DownloadConfig(
        stall_seconds=0.1,
        min_speed_bps=0,
        max_retries=1,
        solr_fallback=False,
        fallback_node_lookup=False,
        persist_host_stats=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r = await asyncio.wait_for(download_plan(plan(tmp_path), cfg, http_client=client), 3)
    assert calls == 2 and r.downloaded == 1 and r.total_bytes_downloaded == len(DATA) - 100
    assert diagnose(tmp_path)["rates"]["300"]["effective_bps"] == pytest.approx(
        (len(DATA) - 100) / 300
    )


async def test_mcp_cancel_requires_current_scope(monkeypatch, tmp_path):
    from cmipget import CMIPClient, JobRecord
    from cmipget.mcp_server import cancel_download_job

    job = JobRecord(
        job_id="test",
        status="running",
        created_at="now",
        updated_at="now",
        output_dir=str(tmp_path),
        total_files=1,
        plan_path="plan",
        authorization={"plan_sha256": "current"},
    )
    cancelled = []
    monkeypatch.setattr(CMIPClient, "get_job", lambda self, key: job)

    def cancel(self, key):
        cancelled.append(key)
        return job.model_copy(update={"status": "cancelled"})

    monkeypatch.setattr(CMIPClient, "cancel_job", cancel)
    assert (await cancel_download_job("test", "old"))["status"] == "review_authorization"
    assert not cancelled
    assert (await cancel_download_job("test", "current"))["job"]["status"] == "cancelled"
    assert cancelled == ["test"]


async def test_discovery_zero_second_endpoint_and_health():
    from cmipget.stac import ESGFStacClient

    def handler(req):
        if "west" in req.url.host:
            return httpx.Response(200, json={"features": [], "numberMatched": 0})
        return httpx.Response(200, json={"features": [{"id": "east-hit"}], "numberMatched": 1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        stac = ESGFStacClient(http_client=http)
        features, count, node = await stac._fetch_raw_features("cmip6", Query(project="cmip6"), 2)
        assert node == "east" and count == 1 and features[0]["id"] == "east-hit"
        assert len(stac.discovery_health) == 2
        assert all(stat == {"ok": 1, "failed": 0} for stat in stac.discovery_health.values())


async def test_worker_rejects_modified_plan(tmp_path, monkeypatch):
    from cmipget import jobs
    from cmipget._job_worker import _run_worker

    class Process:
        pid = 12345

        def wait(self):
            return 0

    monkeypatch.setattr(jobs.subprocess, "Popen", lambda *a, **kw: Process())
    root = tmp_path / "jobs"
    job = jobs.start_job(plan(tmp_path), jobs_dir=root)
    path = root / job.job_id / "plan.json"
    path.write_text(plan(tmp_path, 2).model_dump_json())
    assert await _run_worker(job.job_id, root) == 1
    current = jobs.get_job(job.job_id, jobs_dir=root)
    assert current.status == "failed" and "authorization" in current.error
    assert str(root) in current.handoff["status"]


async def test_quarantine_and_report(tmp_path):
    from cmipget.operations import freeze
    from cmipget.report import render_report, report

    p = plan(tmp_path)
    p.files[0].urls = ["https://example.org/0.nc?secret=hidden"]
    key = freeze(p)

    def handler(req):
        return httpx.Response(200, content=b"X" * len(DATA))

    original = tmp_path / "0.nc"
    original.write_bytes(b"preserve")
    cfg = DownloadConfig(max_retries=0, solr_fallback=False, fallback_node_lookup=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (await download_plan(p, cfg, http_client=client)).failed == 1
    assert original.read_bytes() == b"preserve"
    folder = next((tmp_path / ".cmipget/quarantine").iterdir())
    assert (folder / "payload.bad").read_bytes() == b"X" * len(DATA)
    assert "SHA-256" in (folder / "reason.json").read_text()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=DATA))
    ) as client:
        assert (await download_plan(p, cfg, http_client=client)).downloaded == 1
    assert (await download_plan(p, cfg)).skipped == 1
    data = report(tmp_path, key)
    assert data["summary"]["verified"] == 1 and not data["summary"]["missing"]
    assert "hidden" not in json.dumps(data)
    assert "<table>" in render_report(data, "html")
    assert "example.org" in render_report(data, "markdown")


def test_plan_cli_and_config(tmp_path, monkeypatch):
    from cmipget.client import CMIPClient
    from cmipget.jobs import default_jobs_dir
    from cmipget.operations import settings

    p = plan(tmp_path)
    p.exceeds_limit = True
    p.max_total_gb = 0
    monkeypatch.setattr(CMIPClient, "plan_sync", lambda *a, **kw: p)
    runner = CliRunner()

    def cmd(*args):
        res = runner.invoke(app, [*args, "--json"])
        return json.loads(res.stdout)

    key = cmd("plan", "create")["plan_id"]
    assert not cmd("plan", "inspect", key)["approved"]
    assert "confirmation_required" in cmd("plan", "approve", key)["error"]
    assert cmd("plan", "approve", key, "--yes")["approved"]
    path = default_jobs_dir() / ".plans" / (key + ".json")
    path.chmod(0o600)
    path.write_text("{}")
    assert "changed" in cmd("run", key)["error"]
    config = tmp_path / "config.json"
    exported = cmd("config", "export", str(config))
    assert "proxy" not in exported and "validate_cmd" not in exported
    config.write_text('{"concurrency":7}')
    assert cmd("config", "import", str(config))["concurrency"] == settings().concurrency == 7
    config.write_text('{"validate_cmd":"echo unsafe"}')
    assert cmd("config", "import", str(config))["status"] == "error"
    assert cmd("doctor", str(tmp_path), "--offline")["checks"] == []


def test_dashboard_access(tmp_path, monkeypatch):
    import threading

    from cmipget.dashboard import dashboard_server

    with dashboard_server(tmp_path, 0, "testkey") as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False
            ) as c:
                assert c.get("/state").status_code == 403
                assert c.post("/control").status_code == 403
                assert c.post("/workspace", json={"action": "settings"}).status_code == 403
                c.headers["X-Cmipget-Key"] = "testkey"
                assert c.get("/state", headers={"Origin": "https://example.com"}).status_code == 403
                assert c.get("/state").json()["jobs"] == []
                assert c.get("/center.js").status_code == 200

                def post(action, **args):
                    return c.post("/workspace", json={"action": action, **args})

                assert post("settings", values={"validate_cmd": "unsafe"}).status_code == 400
                assert post("settings", values={"concurrency": 0}).status_code == 400
                assert (
                    post("settings", values={"concurrency": 2}).json()["values"]["concurrency"] == 2
                )
                assert post("settings").json()["values"]["concurrency"] == 2
                assert post("verify", job="../escape").status_code == 400
                assert post("plan", query={"output_dir": "../escape"}).status_code == 400
                assert post("approve", plan_id="a" * 64).status_code == 400
                p = plan(tmp_path)
                p.exceeds_limit = True
                p.max_total_gb = 10
                monkeypatch.setattr("cmipget.client.CMIPClient.plan_sync", lambda *a, **kw: p)
                query = {"project": "cmip6", "variable_id": "tas", "experiment_id": "historical"}
                result = post("plan", query=query).json()
                assert result["stage"] == "review" and "urls" not in result["plan"]["files"][0]
                key = result["plan_id"]
                assert post("run", plan_id=key).status_code == 400
                assert post("approve", plan_id=key, confirm_large="true").status_code == 400
                assert post("approve", plan_id=key, confirm_large=True).json()["approved"]
                assert post("inspect", plan_id=key).json()["stage"] == "approved"
                from types import SimpleNamespace

                monkeypatch.setattr(
                    "cmipget.operations.start_job", lambda *a, **kw: SimpleNamespace(job_id="abc")
                )
                assert post("run", plan_id=key).json()["job_id"] == "abc"
                assert post("run", plan_id=key).status_code == 400
                assert post("approve", plan_id=key, confirm_large=True).status_code == 400
                monkeypatch.setattr(
                    "cmipget.dashboard.get_job",
                    lambda i: SimpleNamespace(output_dir=tmp_path.parent),
                )
                assert post("science", job="outside").status_code == 400
                assert c.get("/state", headers={"Host": "bad.test"}).status_code == 403
        finally:
            server.shutdown()
            thread.join()


async def test_route_and_doctor_range_validation():
    from cmipget.diagnostics import probe
    from cmipget.sources import HostHealthTracker

    fast = "https://a.example/sample.nc"
    slow = "https://b.example/sample.nc"
    tracker = HostHealthTracker()
    tracker.record_success(fast, 1000, 1)
    tracker.record_success(slow, 100, 1)
    assert tracker.evaluate([slow, fast])[0]["host"] == "a.example"
    tracker.record_failure(fast, hard=True)
    assert tracker.evaluate([fast, slow])[0]["host"] == "b.example"

    def handler(req):
        assert req.headers["range"] == "bytes=0-0"
        return httpx.Response(206, headers={"Content-Range": "bytes 0-0/123"}, content=b"x")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (await probe(client, fast, "data", 123))["ok"]
        assert (await probe(client, fast, "data", 321))["error"] == "size_mismatch"


def test_awake_release_and_disable(monkeypatch):
    import io
    import subprocess

    from cmipget.power import awake

    class Proc:
        stdin = io.BytesIO()

        def wait(self, timeout):
            if not self.stdin.closed:
                raise subprocess.TimeoutExpired("test", timeout)
            return 0

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: Proc())
    monkeypatch.delenv("CMIPGET_KEEP_AWAKE", raising=False)
    with awake(True) as status:
        assert status == "active" and not Proc.stdin.closed
    assert Proc.stdin.closed
    monkeypatch.setenv("CMIPGET_KEEP_AWAKE", "0")
    with awake(True) as status:
        assert status == "disabled"


async def test_admission_waits_for_higher_priority(tmp_path):
    gate = asyncio.Event()
    calls = []

    def handler(req):
        calls.append(req.url.path)
        gate.clear()
        return httpx.Response(200, content=DATA)

    gate.set()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(
            download_plan(
                plan(tmp_path, 2), DownloadConfig(concurrency=1), http_client=client, admission=gate
            )
        )
        for _ in range(100):
            if (tmp_path / "0.nc").exists():
                break
            await asyncio.sleep(0.01)
        assert calls == ["/0.nc"] and not task.done()
        gate.set()
        assert (await asyncio.wait_for(task, 3)).downloaded == 2


async def test_shared_repair_checks_authorization_and_contents(tmp_path, monkeypatch):
    pool = tmp_path / "pool"
    pool.mkdir()
    local = pool / "0.nc"
    local.write_bytes(DATA)
    out = tmp_path / "out"
    saved = plan(out)
    item = saved.files[0]
    item.status, item.source, item.local_source_path = "skip_local", "local_pool", str(local)
    saved.files_to_download = saved.bytes_to_download = 0
    saved.files_skipped = saved.files_reused_local = 1
    assert (await download_plan(saved)).skipped == 1
    monkeypatch.delenv("CMIPGET_LOCAL_ROOTS", raising=False)
    with pytest.raises(ValueError, match="CMIPGET_LOCAL_ROOTS"):
        repair_plan(out)
    monkeypatch.setenv("CMIPGET_LOCAL_ROOTS", str(pool))
    checked = repair_plan(out)
    assert checked.total_files == checked.files_reused_local == checked.files_skipped == 1
    assert checked.bytes_to_download == 0
    assert (await download_plan(checked)).skipped == 1
    deferred = repair_plan(out, defer_checks=True)
    local.write_bytes(b"x" * len(DATA))
    with pytest.raises(ValueError, match="Replan"):
        await download_plan(deferred)
    assert (await download_plan(checked)).failed == 1
    local.unlink()
    with pytest.raises(ValueError, match="Replan"):
        repair_plan(out)


async def test_reuse_and_verification_counts(tmp_path):
    from cmipget import verify_manifest
    from cmipget.report import report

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


async def test_unknown_latest_is_inconclusive(tmp_path):
    from cmipget.stac import ESGFStacClient

    def handler(req):
        return httpx.Response(200, json={"id": "ds", "properties": {"version": "v1"}, "assets": {}})

    files = {"0.nc": {"dataset_id": "ds", "project": "cmip7"}}
    (tmp_path / "manifest.json").write_text(json.dumps({"files": files}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        audit = await ESGFStacClient(node="west", http_client=hc).audit_manifest(tmp_path)
    assert audit.errors == 1 and audit.superseded == 0
