from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from cmipget import models
from cmipget.core.filesystem import file_lock
from cmipget.core.space import _DISK_BUFFER_BYTES, _free_disk_bytes
from cmipget.core.storage import _atomic_write_json
from cmipget.discovery.stac import ESGFStacClient
from cmipget.jobs import manager as jm
from cmipget.jobs.journal import _open
from cmipget.jobs.power import awake
from cmipget.planning.approval import refresh_space
from cmipget.transfer.errors import MergeSpaceError
from cmipget.transfer.scheduler import download_plan

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

class _Worker:
    def __init__(self, jdir: Path):
        self.jdir, self.job_file = jdir, jdir / "job.json"
        self.cancel_flag, self.pause = jdir / "cancel.flag", jdir / "pause.flag"
        self.job = jm._load_job(self.job_file)
        self.cancel_event, self.admission, self.task = asyncio.Event(), asyncio.Event(), None
        self.started, self.received, self.last_prog, self._last_prio = None, 0, 0.0, 0.0
        self._last_snap, self._prio_mt, self._prio = None, -1, self.job.priority
        self._peers, self.done_dests, self.verified_fps = {}, set(), {}
        self.failed_files, self.skipped_files = 0, 0
    def _stopped(self) -> bool: return self.cancel_flag.exists() or self.cancel_event.is_set()  # noqa: E701
    def _on_signal(self) -> None:
        self.cancel_event.set()
        if self.task and not self.task.done():
            self.task.cancel()
    def save(self, update: dict[str, Any]) -> None:
        with file_lock(self.jdir / ".job.lock"):
            disk = jm._load_job(self.job_file)
            if disk.status in jm._TERMINAL_STATUSES:
                self.job = disk
                if disk.status == "cancelled":
                    self._on_signal()
                return
            self.job = self.job.model_copy(update={"priority": disk.priority})
            patch = dict(update, updated_at=jm._now_iso())
            if self.cancel_flag.exists():
                self._on_signal()
                if patch.get("status") != "cancelled":
                    patch["status"] = "cancelled"
                    patch.setdefault("error", "Cancelled by user.")
            if self.started is not None:
                bps = self.received / max(time.monotonic() - self.started, 0.001)
                patch.update(session_bytes=self.received, session_bps=bps)
            nxt = patch.get("status", self.job.status)
            if nxt in jm._TERMINAL_STATUSES:
                patch.update(waiting_for=None, current_file=None)
            elif nxt == "paused":
                patch["waiting_for"] = None
            self.job = self.job.model_copy(update=patch)
            jm._save_job(self.job_file, self.job)
    def on_progress(self, done: int, total: int, bdone: int, _tb: int, cur: str | None) -> None:
        snap = (done, self.skipped_files, self.failed_files, bdone, cur)
        now = time.monotonic()
        if snap != self._last_snap and (
            done + self.failed_files >= total or now - self.last_prog >= 0.5
        ):
            self._last_snap, self.last_prog = snap, now
            self.save({
                "completed_files": done,
                "skipped_files": self.skipped_files,
                "failed_files": self.failed_files,
                "bytes_downloaded": bdone,
                "current_file": cur,
            })
    def update_priority(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_prio < 2.0:
            return
        self._last_prio = now
        with suppress(OSError):
            if (mt := self.job_file.stat().st_mtime_ns) != self._prio_mt:
                self._prio, self._prio_mt = jm._load_job(self.job_file).priority, mt
        if higher := jm.PRIORITIES[jm.PRIORITIES.index(self._prio) + 1 :]:
            pat = "*/job.json" if self._prio == "low" else "*/priority.flag"
            for mk in self.jdir.parent.glob(pat):
                if mk.parent == self.jdir or not mk.is_file():
                    continue
                of = mk.parent / "job.json"
                try:
                    omt = of.stat().st_mtime_ns
                except OSError:
                    self._peers.pop(of, None)
                    continue
                if (c := self._peers.get(of)) and c[0] == omt and c[1] != "running":
                    continue
                with suppress(OSError, ValueError):
                    o = jm.get_job(mk.parent.name, jobs_dir=self.jdir.parent)
                    self._peers[of] = (omt, o.status)
                    if o.status == "running" and not o.waiting_for and o.priority in higher:
                        return self.admission.clear()
        self.admission.set()
    def _sync(self, plan: models.DownloadPlan) -> None:
        with suppress(FileNotFoundError, sqlite3.Error), _open(plan.output_dir) as db:
            self.done_dests.update(
                d for (d,) in db.execute(
                    "SELECT dest FROM current_files WHERE state IN ('VERIFIED','COMPLETE')"
                )
            )
        for f in plan.files:
            if f.status == "download" and f.dest_path in self.done_dests:
                p = Path(f.dest_path)
                if p.is_file() and (f.size_bytes is None or p.stat().st_size == f.size_bytes):
                    if f.sha256:
                        if (fp := self.verified_fps.get(f.dest_path)) is not None:
                            f.status = "skip_verified"
                            f._verified = fp
                    else:
                        f.status = "skip_verified"
        plan.files_to_download = sum(f.status == "download" for f in plan.files)
        plan.files_skipped = len(plan.files) - plan.files_to_download
    async def _transfer(
        self, plan: models.DownloadPlan, stac: ESGFStacClient
    ) -> models.DownloadReport:
        req = _DISK_BUFFER_BYTES
        def on_b(n: int) -> None:
            self.received += n
        def on_fc(r: models.FileDownloadResult) -> None:
            if r.status in ("downloaded", "skipped"):
                dest = r.planned_dest_path or r.dest_path
                self.done_dests.add(dest)
                if r.sha256_verified and r._verified is not None:
                    self.verified_fps[dest] = r._verified
                if r.status == "skipped":
                    self.skipped_files += 1
            elif r.status == "failed":
                self.failed_files += 1
                self.save({"failed_files": self.failed_files})
        def on_bo(w: bool) -> None:
            if self.job.waiting_for != (r := "retry" if w else None):
                self.save({"waiting_for": r, "current_file": None})
        while True:
            if self.pause.exists():
                self.save({"status": "paused", "current_file": None})
                while self.pause.exists() and not self._stopped():
                    await asyncio.sleep(0.25)
            if self._stopped():
                raise asyncio.CancelledError
            if plan.files_to_download and _free_disk_bytes(Path(plan.output_dir)) <= req:
                if self.job.waiting_for != "disk" or self.job.status != "running":
                    self.save({"waiting_for": "disk", "status": "running", "current_file": None})
                await asyncio.sleep(2)
                continue
            req = _DISK_BUFFER_BYTES
            self.update_priority(force=True)
            eff = jm.effective_config(self.jdir, self.config)
            self.runtime.update(
                concurrency=str(eff.concurrency), rate_limit_kib=str(eff.rate_limit_kib)
            )
            with awake(self.config.keep_awake) as power:
                self.runtime["keep_awake"] = power
                self.skipped_files, self.failed_files, self._last_snap = 0, 0, None
                self.save({"status": "running", "runtime": self.runtime, "waiting_for": None})
                task = self.task = asyncio.create_task(download_plan(
                    plan, eff, stac_client=stac, on_progress=self.on_progress,
                    on_file_complete=on_fc, on_bytes=on_b, admission=self.admission,
                    on_backoff=on_bo, cancel_event=self.cancel_event,
                ))
                paused = False
                try:
                    while not task.done():
                        if (await asyncio.wait([task], timeout=0.5))[0]:
                            break
                        low = (plan.files_to_download
                               and _free_disk_bytes(Path(plan.output_dir)) <= _DISK_BUFFER_BYTES)
                        if (self.pause.exists() or self.cancel_flag.exists() or low
                                or jm.effective_config(self.jdir, self.config) != eff):
                            paused = not self.cancel_flag.exists()
                            task.cancel()
                            break
                        self.update_priority()
                    return await task
                except asyncio.CancelledError:
                    if not paused or self._stopped():
                        raise
                    self._sync(plan)
                except MergeSpaceError as exc:
                    self._sync(plan)
                    req = exc.required
                    self.save({"waiting_for": "disk", "current_file": None})
                    await asyncio.sleep(2)
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    self.runtime["keep_awake"] = "released"
    async def run(self) -> int:
        if self.cancel_flag.exists():
            self.save({"status": "cancelled", "pid": os.getpid(), "error": "Cancelled by user."})
            return 1
        try:
            rp = (self.jdir / "plan.json").read_bytes()
            rc = (self.jdir / "config.json").read_bytes()
            self.config = models.DownloadConfig.model_validate_json(rc)
            if (px := os.environ.pop("CMIPGET_WORKER_PROXY", None)) and self.config.proxy is None:
                self.config = self.config.model_copy(update={"proxy": px})
            auth = self.job.authorization
            exp, cd = auth.get("plan_sha256"), auth.get("config_sha256")
            if exp and hashlib.sha256(rp).hexdigest() != exp:
                self.save({"status": "failed",
                           "error": "Plan changed since authorization. Replan before starting."})
                return 1
            if cd and hashlib.sha256(rc).hexdigest() != cd:
                self.save({"status": "failed", "error": "Job settings have changed"})
                return 1
            self.started, self._last_snap = time.monotonic(), None
            self.runtime = dict(
                version=models.__version__, module=str(Path(__file__).resolve()),
                python=sys.executable, python_version=sys.version.split()[0],
                platform=sys.platform, started_at=jm._now_iso(),
            )
            print(self.runtime, flush=True)
            self.save(dict(
                status="paused" if self.pause.exists() else "running", pid=os.getpid(),
                runtime=self.runtime, error=None, session_bytes=0, session_bps=0,
                completed_files=0, skipped_files=0, bytes_downloaded=0, failed_files=0,
            ))
            plan = models.DownloadPlan.model_validate_json(rp)
            if exp and auth.get("approved_id") == exp:
                plan = refresh_space(plan).model_copy(update={"exceeds_limit": False})
            async with ESGFStacClient(
                node=self.config.node, proxy=self.config.proxy, timeout=self.config.connect_timeout
            ) as stac:
                rep = await self._transfer(plan, stac)
            rpath = self.jdir / "report.json"
            _atomic_write_json(rpath, rep.model_dump_json(indent=2))
            done = rep.downloaded + rep.skipped
            st = ("completed_with_errors" if done else "failed") if rep.failed else "completed"
            bd = sum(
                result.size_bytes or 0 for result in rep.results
                if result.status in ("downloaded", "skipped")
            )
            self.save(dict(
                status=st, completed_files=done, skipped_files=rep.skipped, failed_files=rep.failed,
                runtime={
                    **self.runtime,
                    "request_failures": str(sum(rep.request_failures.values())),
                    "retry_waits": str(rep.retry_waits),
                    "cooling_deferrals": str(rep.cooling_deferrals),
                },
                current_file=None, report_path=str(rpath), bytes_downloaded=bd,
                error=f"{rep.failed} of {rep.total_files} files failed." if rep.failed else None,
            ))
            return int(bool(rep.failed))
        except asyncio.CancelledError:
            self.save({"status": "cancelled", "error": "Cancelled by user.", "current_file": None})
            return 1
        except Exception as exc:
            st = "cancelled" if self._stopped() else "failed"
            self.save({"status": st, "error": str(exc), "current_file": None})
            return 1

async def _run_worker(job_id: str, jobs_root: Path) -> int:
    jdir, lock_fh = jm._job_dir(jobs_root, job_id), None
    if fcntl is not None:
        lock_fh = (jdir / "worker.lock").open("a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock_fh.close()
            return 1
    handlers, loop = [], asyncio.get_running_loop()
    try:
        w = _Worker(jdir)
        for sig in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError):
                loop.add_signal_handler(sig, w._on_signal)
                handlers.append(sig)
        return await w.run()
    finally:
        for sig in handlers:
            loop.remove_signal_handler(sig)
        if lock_fh is not None:
            with suppress(OSError):
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()

def main() -> int:
    if len(sys.argv) < 3:
        return 2
    job_id, root = sys.argv[1], Path(sys.argv[2])
    if sys.argv[3:] == ["--child"]:
        return asyncio.run(_run_worker(job_id, root))
    jdir, child, stopping = jm._job_dir(root, job_id), None, False
    path = jdir / "job.json"
    def _fwd(_sig: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True
        if child and child.poll() is None:
            with suppress(OSError):
                child.terminate()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with suppress(ValueError, OSError):
            signal.signal(sig, _fwd)
    for att in range(4):
        if stopping or (jdir / "cancel.flag").exists():
            return 1
        child = subprocess.Popen(
            [sys.executable, "-m", "cmipget._job_worker", job_id, str(root), "--child"]
        )
        if stopping or (jdir / "cancel.flag").exists():
            with suppress(OSError):
                child.terminate()
            return child.wait()
        rc = child.wait()
        if stopping:
            return rc
        with file_lock(jdir / ".job.lock"):
            job = jm._load_job(path)
            if job.status in jm._TERMINAL_STATUSES or (jdir / "cancel.flag").exists():
                return rc
            print(f"Unexpected worker exit {rc}, attempt {att + 1}", flush=True)
            job.updated_at, job.pid = jm._now_iso(), None
            if att == 3:
                job.status, job.waiting_for, job.current_file = "failed", None, None
                job.error = f"Worker exited with {rc} after three restarts"
            else:
                job.restarts, job.waiting_for = job.restarts + 1, "restart"
            jm._save_job(path, job)
        if att < 3:
            time.sleep(2**att)
    return 1

if __name__ == "__main__":
    raise SystemExit(main())
