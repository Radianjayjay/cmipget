import asyncio
import json
import sys
import time

import httpx

from cmipget import (
    DownloadConfig,
)
from tests.fixtures.plans import DATA, plan


async def test_worker_rejects_modified_plan(tmp_path, monkeypatch):
    from cmipget.jobs import manager as jobs
    from cmipget.jobs.worker import _run_worker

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


async def test_worker_retries_throttled_host_without_recovery_rounds(tmp_path, monkeypatch):
    from cmipget.jobs import manager as jobs
    from cmipget.jobs.worker import _run_worker
    from cmipget.transfer import scheduler

    class Process:
        pid = 12345

        def wait(self):
            return 0

    requests = []

    def handler(request):
        requests.append((request.url.path, time.monotonic()))
        if len(requests) <= 2:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, content=DATA)

    monkeypatch.setattr(jobs.subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(
        scheduler, "_make_client",
        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    cfg = DownloadConfig(
        concurrency=2, max_retries=4, solr_fallback=False,
        fallback_node_lookup=False, keep_awake=False,
    )
    assert cfg.recovery_rounds == 0
    root = tmp_path / "jobs"
    job = jobs.start_job(plan(tmp_path / "data", 2), cfg, jobs_dir=root)
    assert await asyncio.wait_for(_run_worker(job.job_id, root), 10) == 0
    current = jobs.get_job(job.job_id, jobs_dir=root)
    assert current.status == "completed" and current.completed_files == 2
    assert sorted(path for path, _ in requests[2:]) == ["/0.nc", "/1.nc"]
    assert min(at - requests[1][1] for _, at in requests[2:]) >= 3
    report = jobs.read_job_report(job.job_id, jobs_dir=root)
    assert report["request_failures"] == {"HTTP_429": 2}
    assert report["retry_waits"] >= 2
    assert current.runtime["request_failures"] == "2"
    assert current.runtime["retry_waits"] == str(report["retry_waits"])


def test_awake_release_and_disable(monkeypatch):
    import io
    import subprocess

    from cmipget.jobs.power import awake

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


async def test_disk_wait_and_cancel(tmp_path, monkeypatch):
    from cmipget.jobs import manager as jobs
    from cmipget.jobs import worker

    class Dummy:
        pid = 900000000

        def wait(self):
            pass

    monkeypatch.setattr(jobs.subprocess, "Popen", lambda *args, **kwargs: Dummy())
    p = plan(tmp_path)
    (tmp_path / "0.nc").write_bytes(DATA)
    job = jobs.start_job(p, DownloadConfig(keep_awake=False))
    space = iter([0, 10**9])
    monkeypatch.setattr(worker, "_free_disk_bytes", lambda _: next(space, 10**9))
    path = jobs.default_jobs_dir() / job.job_id / "job.json"
    real_sleep = asyncio.sleep

    async def fast(t):
        if t == 2:
            assert json.loads(path.read_text())["waiting_for"] == "disk"
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast)
    assert await worker._run_worker(job.job_id, jobs.default_jobs_dir()) == 0
    assert json.loads(path.read_text())["waiting_for"] is None
