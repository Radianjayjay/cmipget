import asyncio
import json

import httpx
import pytest
from typer.testing import CliRunner

from cmipget import (
    DownloadConfig,
    DownloadPlan,
    diagnose,
    download_plan,
    repair_plan,
)
from cmipget.cli import app
from cmipget.jobs.journal import journal_path
from cmipget.mcp.tools import diagnose_download, repair_download
from cmipget.web.reports import render
from tests.fixtures.plans import DATA, plan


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


async def test_only_one_writer_and_cancelled_state(tmp_path, monkeypatch):
    from cmipget.validation.diagnostics import doctor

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


def test_orphaned_queue(tmp_path):
    from cmipget.jobs.journal import Journal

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
    import cmipget.validation.checksum as planner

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


def test_repair_is_scoped_to_latest_plan(tmp_path):
    from cmipget.jobs.journal import Journal

    old = plan(tmp_path, 2)
    Journal(tmp_path, old).close()
    Journal(tmp_path, plan(tmp_path)).close()
    assert [f.filename for f in repair_plan(tmp_path).files] == ["0.nc"]
    assert [f["filename"] for f in diagnose(tmp_path)["files"]] == ["0.nc"]


async def test_prune_only_expired_completed_orphan_queues(tmp_path):
    import sqlite3
    from contextlib import closing

    from cmipget.jobs.manager import prune_jobs

    output = tmp_path / "completed"
    failed = tmp_path / "failed"
    cfg = DownloadConfig(max_retries=0, fallback_node_lookup=False, solr_fallback=False)

    def serve(request):
        return httpx.Response(200, content=DATA)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        assert (await download_plan(plan(output), cfg, http_client=client)).downloaded == 1
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(404))
    ) as client:
        assert (await download_plan(plan(failed), cfg, http_client=client)).failed == 1

    queue = journal_path(output)
    lease = queue.with_name("writer.sqlite")
    assert prune_jobs(older_than_days=0, clean_orphans=True)["removed_transfers"] == 0
    output.rename(tmp_path / "moved")
    failed.rename(tmp_path / "failed-moved")
    assert prune_jobs(clean_orphans=True)["removed_transfers"] == 0
    assert prune_jobs(older_than_days=0)["removed_transfers"] == 0
    with closing(sqlite3.connect(lease)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert prune_jobs(older_than_days=0, clean_orphans=True)["removed_transfers"] == 0

    cmd = ["jobs", "prune", "--older-than-days", "0", "--clean-orphans", "--json"]
    preview = CliRunner().invoke(app, [*cmd, "--dry-run"])
    assert preview.exit_code == 0 and json.loads(preview.stdout)["removed_transfers"] == 1
    assert queue.exists()
    result = CliRunner().invoke(app, cmd)
    assert result.exit_code == 0 and json.loads(result.stdout)["removed_transfers"] == 1
    assert lease.exists() and not queue.exists()
    assert journal_path(failed).exists()
    assert (tmp_path / "moved" / "0.nc").read_bytes() == DATA
    assert prune_jobs(older_than_days=0, clean_orphans=True)["removed_transfers"] == 0
