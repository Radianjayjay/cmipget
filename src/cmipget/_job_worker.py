from __future__ import annotations

import asyncio
import os
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cmipget.downloader import download_plan
from cmipget.jobs import _atomic_write_json, _job_dir
from cmipget.models import DownloadConfig, DownloadPlan, DownloadReport, JobRecord
from cmipget.sources import file_lock
from cmipget.stac import ESGFStacClient

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]


async def _run_worker(job_id: str, jobs_root: Path) -> int:
    jdir = _job_dir(jobs_root, job_id)
    job_file = jdir / "job.json"
    cancel_flag = jdir / "cancel.flag"
    plan = DownloadPlan.model_validate_json((jdir / "plan.json").read_text(encoding="utf-8"))
    config = DownloadConfig.model_validate_json((jdir / "config.json").read_text(encoding="utf-8"))
    env_proxy = os.environ.pop("CMIPGET_WORKER_PROXY", None)
    if env_proxy and config.proxy is None:
        config = config.model_copy(update={"proxy": env_proxy})
    job = JobRecord.model_validate_json(job_file.read_text(encoding="utf-8"))

    worker_lock_fh: Any = None
    if fcntl is not None:
        worker_lock_fh = (jdir / "worker.lock").open("a+", encoding="utf-8")
        try:
            fcntl.flock(worker_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            pass

    cancel_event = asyncio.Event()
    download_task: asyncio.Task[DownloadReport] | None = None
    loop = asyncio.get_running_loop()

    def _on_signal() -> None:
        cancel_event.set()
        if download_task is not None and not download_task.done():
            download_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_signal)
        except NotImplementedError:
            pass

    def save(update: dict) -> None:
        nonlocal job
        with file_lock(jdir / ".job.lock"):
            if cancel_flag.exists():
                cancel_event.set()
                if download_task is not None and not download_task.done():
                    download_task.cancel()
                if update.get("status") not in ("cancelled", "failed"):
                    update["status"] = "cancelled"
                    update.setdefault("error", "Cancelled by user.")
            update["updated_at"] = datetime.now(timezone.utc).isoformat()
            job = job.model_copy(update=update)
            _atomic_write_json(job_file, job.model_dump_json(indent=2))

    try:
        if cancel_flag.exists():
            save({"status": "cancelled", "pid": os.getpid(), "error": "Cancelled by user."})
            return 1

        save({"status": "running", "pid": os.getpid()})

        def on_progress(
            completed: int,
            _total: int,
            bytes_done: int,
            _total_bytes: int,
            current_file: str | None,
        ) -> None:
            save(
                {
                    "completed_files": completed,
                    "bytes_downloaded": bytes_done,
                    "current_file": current_file,
                }
            )

        try:
            async with ESGFStacClient(
                node=config.node,
                proxy=config.proxy,
                timeout=config.connect_timeout,
            ) as stac:
                download_task = asyncio.create_task(
                    download_plan(
                        plan,
                        config,
                        stac_client=stac,
                        on_progress=on_progress,
                        cancel_event=cancel_event,
                    )
                )
                report = await download_task
            report_path = jdir / "report.json"
            _atomic_write_json(report_path, report.model_dump_json(indent=2))

            bytes_accounted = sum(
                r.size_bytes or 0 for r in report.results if r.status in ("downloaded", "skipped")
            )
            if report.failed > 0:
                final_status = (
                    "failed"
                    if (report.downloaded == 0 and report.skipped == 0)
                    else "completed_with_errors"
                )
                save(
                    {
                        "status": final_status,
                        "completed_files": report.downloaded + report.skipped,
                        "skipped_files": report.skipped,
                        "failed_files": report.failed,
                        "bytes_downloaded": bytes_accounted,
                        "current_file": None,
                        "error": f"{report.failed} of {report.total_files} files failed.",
                        "report_path": str(report_path),
                    }
                )
                return 1

            save(
                {
                    "status": "completed",
                    "completed_files": report.downloaded + report.skipped,
                    "skipped_files": report.skipped,
                    "failed_files": 0,
                    "bytes_downloaded": bytes_accounted,
                    "current_file": None,
                    "report_path": str(report_path),
                }
            )
            return 0
        except asyncio.CancelledError:
            save({"status": "cancelled", "error": "Cancelled by user.", "current_file": None})
            return 1
        except Exception as exc:
            status = "cancelled" if (cancel_event.is_set() or cancel_flag.exists()) else "failed"
            save({"status": status, "error": str(exc), "current_file": None})
            return 1
    finally:
        if worker_lock_fh is not None:
            try:
                fcntl.flock(worker_lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            worker_lock_fh.close()


def main() -> int:
    if len(sys.argv) < 3:
        return 2
    return asyncio.run(_run_worker(sys.argv[1], Path(sys.argv[2])))


if __name__ == "__main__":
    raise SystemExit(main())
