from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cmipget.core.filesystem import file_lock
from cmipget.core.space import _DISK_BUFFER_BYTES, _free_disk_bytes
from cmipget.core.storage import _atomic_write_json
from cmipget.discovery.stac import ESGFStacClient
from cmipget.jobs.manager import PRIORITIES, _job_dir, effective_config, get_job
from cmipget.jobs.power import awake
from cmipget.models import DownloadConfig, DownloadPlan, DownloadReport, JobRecord, __version__
from cmipget.planning.approval import refresh_space
from cmipget.transfer.errors import MergeSpaceError
from cmipget.transfer.scheduler import download_plan

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]


def _save_report(jdir: Path, report: DownloadReport, save) -> int:
    report_path = jdir / "report.json"
    _atomic_write_json(report_path, report.model_dump_json(indent=2))
    completed = report.downloaded + report.skipped
    status = "completed"
    if report.failed:
        status = "completed_with_errors" if completed else "failed"
    save(
        dict(
            status=status,
            completed_files=completed,
            skipped_files=report.skipped,
            failed_files=report.failed,
            bytes_downloaded=sum(
                r.size_bytes or 0 for r in report.results if r.status in ("downloaded", "skipped")
            ),
            current_file=None,
            error=f"{report.failed} of {report.total_files} files failed."
            if report.failed
            else None,
            report_path=str(report_path),
        )
    )
    return int(bool(report.failed))


class _Worker:
    def __init__(self, jdir: Path):
        self.jdir = jdir
        self.job_file = self.jdir / "job.json"
        self.cancel_flag = self.jdir / "cancel.flag"

        self.job = JobRecord.model_validate_json(self.job_file.read_text(encoding="utf-8"))

        self.cancel_event = asyncio.Event()
        self.download_task: asyncio.Task[DownloadReport] | None = None

        self.started: float | None = None
        self.received = 0
        self.last_progress = 0.0

        self.pause = self.jdir / "pause.flag"
        self.admission = asyncio.Event()

    def _on_signal(self) -> None:
        self.cancel_event.set()
        if self.download_task is not None and not self.download_task.done():
            self.download_task.cancel()

    def save(self, update: dict) -> None:
        with file_lock(self.jdir / ".job.lock"):
            self.job.priority = JobRecord.model_validate_json(self.job_file.read_bytes()).priority
            if self.cancel_flag.exists():
                self.cancel_event.set()
                if self.download_task is not None and not self.download_task.done():
                    self.download_task.cancel()
                if update.get("status") not in ("cancelled", "failed"):
                    update["status"] = "cancelled"
                    update.setdefault("error", "Cancelled by user.")
            if self.started is not None:
                update.update(
                    session_bytes=self.received,
                    session_bps=self.received / max(time.monotonic() - self.started, 0.001),
                )
            update["updated_at"] = datetime.now(timezone.utc).isoformat()
            if update.get("status") in (
                "paused",
                "cancelled",
                "failed",
                "completed",
                "completed_with_errors",
            ):
                update["waiting_for"] = None
            self.job = self.job.model_copy(update=update)
            _atomic_write_json(self.job_file, self.job.model_dump_json(indent=2))

    def on_bytes(self, n: int) -> None:
        self.received += n

    def on_backoff(self, waiting: bool):
        reason = "retry" if waiting else None
        if self.job.waiting_for != reason:
            self.save({"waiting_for": reason, "current_file": None})

    def on_progress(
        self,
        completed: int,
        _total: int,
        bytes_done: int,
        _total_bytes: int,
        current_file: str | None,
    ) -> None:
        now = time.monotonic()
        if completed < _total and now - self.last_progress < 0.5:
            return
        self.last_progress = now
        self.save(
            {
                "completed_files": completed,
                "bytes_downloaded": bytes_done,
                "current_file": current_file,
            }
        )

    def update_priority(self):
        current = JobRecord.model_validate_json(self.job_file.read_bytes())
        priorities = PRIORITIES[PRIORITIES.index(current.priority) + 1 :]
        if priorities:
            for marker in self.jdir.parent.glob(
                "*/job.json" if current.priority == "low" else "*/priority.flag"
            ):
                if marker.parent == self.jdir or not marker.is_file():
                    continue
                try:
                    other = get_job(marker.parent.name, jobs_dir=self.jdir.parent)
                except (OSError, ValueError):
                    continue
                if (
                    other.status == "running"
                    and not other.waiting_for
                    and other.priority in priorities
                ):
                    self.admission.clear()
                    return
        self.admission.set()

    async def _monitor(self, plan, effective) -> DownloadReport | None:
        assert self.download_task is not None
        paused = False
        try:
            while not self.download_task.done():
                done, _ = await asyncio.wait([self.download_task], timeout=0.5)
                if done:
                    break
                low_disk = (
                    plan.files_to_download
                    and _free_disk_bytes(Path(plan.output_dir)) <= _DISK_BUFFER_BYTES
                )
                changed = effective_config(self.jdir, self.config) != effective
                if self.pause.exists() or self.cancel_flag.exists() or low_disk or changed:
                    paused = not self.cancel_flag.exists()
                    self.download_task.cancel()
                    break
                self.update_priority()
            return await self.download_task

        except asyncio.CancelledError:
            if not paused or self.cancel_event.is_set() or self.cancel_flag.exists():
                raise

            return None
        finally:
            if not self.download_task.done():
                self.download_task.cancel()
                await asyncio.gather(self.download_task, return_exceptions=True)
            self.runtime["keep_awake"] = "released"

    async def _transfer(self, plan: DownloadPlan, stac: ESGFStacClient) -> DownloadReport:
        required_space = _DISK_BUFFER_BYTES
        while True:
            if self.pause.exists():
                self.save({"status": "paused", "current_file": None})
                while (
                    self.pause.exists()
                    and not self.cancel_flag.exists()
                    and not self.cancel_event.is_set()
                ):
                    await asyncio.sleep(0.25)
            if self.cancel_flag.exists() or self.cancel_event.is_set():
                raise asyncio.CancelledError
            if plan.files_to_download and _free_disk_bytes(Path(plan.output_dir)) <= required_space:
                if self.job.waiting_for != "disk" or self.job.status != "running":
                    self.save({"waiting_for": "disk", "status": "running", "current_file": None})
                await asyncio.sleep(2)
                continue
            required_space = _DISK_BUFFER_BYTES
            self.update_priority()
            effective = effective_config(self.jdir, self.config)
            self.runtime.update(
                concurrency=str(effective.concurrency),
                rate_limit_kib=str(effective.rate_limit_kib),
            )
            with awake(self.config.keep_awake) as power:
                self.runtime["keep_awake"] = power
                self.save({"status": "running", "runtime": self.runtime, "waiting_for": None})
                self.download_task = asyncio.create_task(
                    download_plan(
                        plan,
                        effective,
                        stac_client=stac,
                        on_progress=self.on_progress,
                        on_bytes=self.on_bytes,
                        admission=self.admission,
                        on_backoff=self.on_backoff,
                        cancel_event=self.cancel_event,
                    )
                )

                try:
                    report = await self._monitor(plan, effective)
                    if report is not None:
                        return report
                except MergeSpaceError as exc:
                    required_space = exc.required
                    self.save({"waiting_for": "disk", "current_file": None})
                    await asyncio.sleep(2)

    async def run(self) -> int:
        if self.cancel_flag.exists():
            self.save({"status": "cancelled", "pid": os.getpid(), "error": "Cancelled by user."})
            return 1

        try:
            raw_plan = (self.jdir / "plan.json").read_bytes()
            raw_config = (self.jdir / "config.json").read_bytes()
            self.config = DownloadConfig.model_validate_json(raw_config)
            env_proxy = os.environ.pop("CMIPGET_WORKER_PROXY", None)
            if env_proxy and self.config.proxy is None:
                self.config = self.config.model_copy(update={"proxy": env_proxy})

            expected = self.job.authorization.get("plan_sha256")
            if expected and hashlib.sha256(raw_plan).hexdigest() != expected:
                self.save(
                    {
                        "status": "failed",
                        "error": "Plan changed since authorization. Replan before starting.",
                    }
                )
                return 1
            cfg_digest = self.job.authorization.get("config_sha256")
            if cfg_digest and hashlib.sha256(raw_config).hexdigest() != cfg_digest:
                self.save({"status": "failed", "error": "Job settings have changed"})
                return 1
            self.started = time.monotonic()
            self.runtime = dict(
                version=__version__,
                module=str(Path(__file__).resolve()),
                python=sys.executable,
                python_version=sys.version.split()[0],
                platform=sys.platform,
                started_at=datetime.now(timezone.utc).isoformat(),
            )
            print(self.runtime, flush=True)
            self.save(
                {
                    "status": "running",
                    "pid": os.getpid(),
                    "runtime": self.runtime,
                    "error": None,
                    "session_bytes": 0,
                    "session_bps": 0,
                    "completed_files": 0,
                    "failed_files": 0,
                }
            )

            plan = DownloadPlan.model_validate_json(raw_plan)
            # Only the verified frozen plan may consume its recorded size approval.
            if expected and self.job.authorization.get("approved_id") == expected:
                plan = refresh_space(plan).model_copy(update={"exceeds_limit": False})
            async with ESGFStacClient(
                node=self.config.node,
                proxy=self.config.proxy,
                timeout=self.config.connect_timeout,
            ) as stac:
                report = await self._transfer(plan, stac)
            return _save_report(self.jdir, report, self.save)
        except asyncio.CancelledError:
            self.save({"status": "cancelled", "error": "Cancelled by user.", "current_file": None})
            return 1
        except Exception as exc:
            status = (
                "cancelled"
                if (self.cancel_event.is_set() or self.cancel_flag.exists())
                else "failed"
            )
            self.save({"status": status, "error": str(exc), "current_file": None})
            return 1


async def _run_worker(job_id: str, jobs_root: Path) -> int:
    jdir = _job_dir(jobs_root, job_id)

    worker_lock_fh: Any = None
    if fcntl is not None:
        worker_lock_fh = (jdir / "worker.lock").open("a+", encoding="utf-8")
        try:
            fcntl.flock(worker_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            worker_lock_fh.close()
            return 1

    handlers = []
    loop = asyncio.get_running_loop()
    try:
        worker = _Worker(jdir)
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, worker._on_signal)
                handlers.append(sig)
            except NotImplementedError:
                pass
        return await worker.run()
    finally:
        for sig in handlers:
            loop.remove_signal_handler(sig)
        if worker_lock_fh is not None:
            try:
                fcntl.flock(worker_lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            worker_lock_fh.close()
