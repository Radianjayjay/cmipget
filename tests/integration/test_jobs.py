from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from cmipget.jobs import manager
from cmipget.jobs.manager import cancel_job, get_job, list_jobs, read_job_report, start_job
from cmipget.models import (
    DownloadConfig,
    DownloadPlan,
    JobRecord,
    PlannedFile,
    Query,
    SearchResult,
)
from cmipget.planning.planner import build_plan
from cmipget.transfer.scheduler import download_plan
from cmipget.validation.verify import verify_manifest
from tests.fixtures.http_server import _make_dataset, _RangeFixtureServer


def test_prune_skips_live_supervisor_and_reports_delete_failure(tmp_path, monkeypatch):
    jdir = tmp_path / "job_stopping"
    jdir.mkdir()
    now = manager._now_iso()
    job = JobRecord(
        job_id=jdir.name, status="cancelled", created_at=now, updated_at=now,
        output_dir=str(tmp_path / "data"), total_files=1, plan_path=str(jdir / "plan.json"),
    )
    (jdir / "job.json").write_text(job.model_dump_json(), encoding="utf-8")
    (jdir / "worker.pid").write_text("12345", encoding="utf-8")

    monkeypatch.setattr(manager, "_pid_alive", lambda pid, _job_id: pid == 12345)
    live = manager.prune_jobs(tmp_path, older_than_days=0)
    assert live["removed_jobs"] == 0
    assert jdir.exists()

    def deny_delete(path):
        raise PermissionError(f"cannot remove {path}")

    monkeypatch.setattr(manager, "_pid_alive", lambda *_: False)
    monkeypatch.setattr(manager.shutil, "rmtree", deny_delete)
    failed = manager.prune_jobs(tmp_path, older_than_days=0)
    assert failed["removed_jobs"] == failed["freed_bytes"] == 0
    assert "cannot remove" in failed["warnings"][0]
    assert jdir.exists()


def test_background_jobs_complete_cancel_permissions_and_validation(tmp_path: Path) -> None:
    payload = b"0123456789ABCDEF" * 4096  # 64 KB
    fname = "tas_tavg-h2m-hxy-u_mon_glb_gn_M1_historical_r1i1p1f1_200001-201412.nc"
    with _RangeFixtureServer(
        {f"/fast/{fname}": payload, f"/slow/{fname}": payload},
        slow_paths={f"/slow/{fname}"},
    ) as srv:
        q = Query(project="cmip7")
        jobs_dir = tmp_path / "jobs"

        for bad_id in ("../evil", "/tmp/evil", "a/b"):
            with pytest.raises(ValueError, match="Invalid job_id"):
                get_job(bad_id, jobs_dir=jobs_dir)
            with pytest.raises(ValueError, match="Invalid job_id"):
                cancel_job(bad_id, jobs_dir=jobs_dir)
            with pytest.raises(ValueError, match="Invalid job_id"):
                read_job_report(bad_id, jobs_dir=jobs_dir)

        ds_fast = _make_dataset(f"{srv.base_url}/fast/{fname}", payload, fname)
        plan_fast = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_fast]),
            tmp_path / "out_fast",
        )
        job = start_job(plan_fast, DownloadConfig(), jobs_dir=jobs_dir)

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            cur = get_job(job.job_id, jobs_dir=jobs_dir)
            if cur.status in ("completed", "failed", "completed_with_errors"):
                break
            time.sleep(0.1)
        assert cur.status == "completed"
        assert cur.completed_files == 1
        assert cur.dataset_label == "CMIP7 · M1 · historical · tas"
        assert cur.size_known
        rep = read_job_report(job.job_id, jobs_dir=jobs_dir)
        assert rep is not None and rep["downloaded"] == 1
        assert len(list_jobs(jobs_dir=jobs_dir)) == 1

        ds_slow = _make_dataset(f"{srv.base_url}/slow/{fname}", payload, fname)
        plan_slow = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_slow]),
            tmp_path / "out_slow",
        )
        # Proxy credentials must never persist in config.json (passed via env instead)
        cred_job = start_job(
            plan_slow,
            DownloadConfig(proxy="http://u:p@127.0.0.1:9"),
            jobs_dir=jobs_dir,
        )
        cfg_file = jobs_dir / cred_job.job_id / "config.json"
        assert stat.S_IMODE(os.stat(cfg_file).st_mode) == 0o600
        assert json.loads(cfg_file.read_text(encoding="utf-8"))["proxy"] is None
        cancel_job(cred_job.job_id, jobs_dir=jobs_dir)

        # Real slow download cancellation (without unreachable proxy) stops worker promptly
        slow_job = start_job(plan_slow, DownloadConfig(), jobs_dir=jobs_dir)
        run_deadline = time.monotonic() + 5.0
        while time.monotonic() < run_deadline:
            if get_job(slow_job.job_id, jobs_dir=jobs_dir).status == "running":
                break
            time.sleep(0.05)
        cancelled = cancel_job(slow_job.job_id, jobs_dir=jobs_dir)
        assert cancelled.status == "cancelled"
        time.sleep(0.4)
        assert get_job(slow_job.job_id, jobs_dir=jobs_dir).status == "cancelled"
        assert not Path(plan_slow.files[0].dest_path).exists()

        # Cancellation event during download_plan preserves finished files in manifest.json
        out_cancel = tmp_path / "out_cancel"
        f_ok = PlannedFile(
            dataset_id="ds1",
            project="cmip7",
            filename="ok.nc",
            dest_path=str(out_cancel / "ok.nc"),
            urls=[f"{srv.base_url}/fast/{fname}"],
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
        f_slow = PlannedFile(
            dataset_id="ds2",
            project="cmip7",
            filename="slow.nc",
            dest_path=str(out_cancel / "slow.nc"),
            urls=[f"{srv.base_url}/slow/{fname}"],
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
        p_cancel = DownloadPlan(
            query=q,
            output_dir=str(out_cancel),
            layout="flat",
            total_files=2,
            files_to_download=2,
            files_skipped=0,
            total_bytes=2 * len(payload),
            bytes_to_download=2 * len(payload),
            free_disk_bytes=10**9,
            disk_ok=True,
            exceeds_limit=False,
            files=[f_ok, f_slow],
        )
        ev = asyncio.Event()

        async def _run_cancel() -> None:
            def _on_prog(completed: int, *_args: object) -> None:
                if completed >= 1:
                    ev.set()

            with pytest.raises(RuntimeError, match="cancelled"):
                await download_plan(
                    p_cancel,
                    DownloadConfig(concurrency=2),
                    on_progress=_on_prog,
                    cancel_event=ev,
                )

        asyncio.run(_run_cancel())
        assert verify_manifest(out_cancel).ok == 1


def test_cache_and_jobs_isolated_by_conftest(tmp_path: Path) -> None:
    from cmipget.core.filesystem import default_cache_dir
    from cmipget.core.storage import default_jobs_dir

    assert str(tmp_path) in str(default_cache_dir())
    assert str(tmp_path) in str(default_jobs_dir())


def test_approved_pause_resume_retry(tmp_path, monkeypatch):
    from cmipget.jobs.manager import control
    from cmipget.operations import run_saved
    from cmipget.planning.approval import freeze, saved
    from cmipget.web.api import snapshot

    def wait(job, status):
        for _ in range(180):
            current = get_job(job.job_id)
            if current.status == status:
                return current
            time.sleep(0.05)
        pytest.fail(str(current))

    monkeypatch.setenv("CMIPGET_KEEP_AWAKE", "0")
    data = b"h" * 131072
    with _RangeFixtureServer({"/test.nc": data}, slow_paths={"/test.nc"}) as server:
        ds = _make_dataset(server.base_url + "/test.nc", data, "test.nc")
        q = Query()
        p = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
            tmp_path / "out",
            layout="flat",
        )
        p.exceeds_limit = True
        p.max_total_gb = 0
        # Disk space has recovered since the plan was frozen.
        p.disk_ok = False
        p.free_disk_bytes = 0
        key = freeze(p)
        with pytest.raises(ValueError, match="approval_required"):
            run_saved(key)
        saved(key, approve=True, yes=True)
        job = run_saved(key, DownloadConfig(max_retries=0))
        try:
            wait(job, "running")
            for _ in range(100):
                if server.requests:
                    break
                time.sleep(0.03)
            assert server.requests
            assert control(job.job_id, "high").priority == "high"
            control(job.job_id, "pause")
            paused = wait(job, "paused")
            assert paused.priority == "high"
            assert paused.authorization["approved_id"] == key
            assert (tmp_path / "out/test.nc.part").stat().st_size > 0
            server.slow_paths.clear()
            control(job.job_id, "resume")
            wait(job, "completed")
            assert server.requests[-1][1].startswith("bytes=")
            assert (tmp_path / "out/test.nc").read_bytes() == data
            state = snapshot(None, job.job_id, 0)
            assert state["events"] and not snapshot(None, job.job_id, state["offset"])["events"]
        finally:
            if get_job(job.job_id).status in ("queued", "running", "paused"):
                cancel_job(job.job_id)

        (tmp_path / "out/test.nc").unlink()
        server.files.clear()
        failed = run_saved(key, DownloadConfig(max_retries=0))
        wait(failed, "failed")
        (Path(failed.plan_path).parent / "limits.json").write_text(
            json.dumps({"concurrency": 2, "rate_limit_kib": 1024})
        )
        server.files["/test.nc"] = data
        second = control(failed.job_id, "retry")
        assert second.job_id != failed.job_id
        assert wait(second, "completed").runtime["rate_limit_kib"] == "1024"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process fault injection")
def test_supervisor_recovers_killed_worker(tmp_path):
    import signal

    from cmipget.jobs.manager import control

    data = b"r" * 131072
    with _RangeFixtureServer({"/test.nc": data}, slow_paths={"/test.nc"}) as server:
        ds = _make_dataset(server.base_url + "/test.nc", data, "test.nc")
        q = Query()
        p = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
            tmp_path,
            layout="flat",
        )
        started = start_job(p, DownloadConfig(max_retries=0, keep_awake=False))
        part = tmp_path / "test.nc.part"
        try:
            for _ in range(200):
                job = get_job(started.job_id)
                if job.status == "running" and part.exists() and part.stat().st_size > 0:
                    break
                time.sleep(0.04)
            assert job.pid and job.pid != started.pid and part.stat().st_size > 0
            with pytest.raises(ValueError):
                control(job.job_id, "limits", limits={"concurrency": 0, "rate_limit_kib": 2})
            os.kill(job.pid, signal.SIGKILL)
            server.slow_paths.clear()
            control(job.job_id, "limits", limits={"concurrency": 2, "rate_limit_kib": 256})
            for _ in range(300):
                recovered = get_job(started.job_id)
                if recovered.status not in ("running", "queued"):
                    break
                time.sleep(0.04)
            assert recovered.status == "completed" and recovered.restarts == 1
            assert recovered.runtime["rate_limit_kib"] == "256"
            assert server.requests[-1][1].startswith("bytes=")
            assert verify_manifest(tmp_path).ok == 1
        finally:
            cancel_job(started.job_id)


async def test_volume_guard_and_approved_replay(tmp_path):
    from cmipget.operations import freeze, saved
    from tests.fixtures.plans import plan

    p = plan(tmp_path)
    p.exceeds_limit = True
    p.max_total_gb = 0
    with pytest.raises(ValueError, match="confirmation_required"):
        await download_plan(p)
    with pytest.raises(ValueError, match="confirmation_required"):
        start_job(p)
    key = freeze(p)
    saved(key, approve=True, yes=True)
    with pytest.raises(ValueError, match="approved plan"):
        start_job(p.model_copy(update={"total_bytes": 999}), approved_id=key)
