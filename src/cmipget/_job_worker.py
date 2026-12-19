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

from cmipget.downloader import download_plan
from cmipget.jobs import PRIORITIES, _atomic_write_json, _job_dir, get_job
from cmipget.models import DownloadConfig, DownloadPlan, DownloadReport, JobRecord, __version__
from cmipget.power import awake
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
    raw_plan = (jdir / "plan.json").read_bytes()
    raw_config = (jdir / "config.json").read_bytes()
    config = DownloadConfig.model_validate_json(raw_config)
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
            worker_lock_fh.close()
            return 1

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

    started: float | None = None
    received = 0

    def save(update: dict) -> None:
        nonlocal job
        with file_lock(jdir / ".job.lock"):
            job.priority = JobRecord.model_validate_json(job_file.read_bytes()).priority
            if cancel_flag.exists():
                cancel_event.set()
                if download_task is not None and not download_task.done():
                    download_task.cancel()
                if update.get("status") not in ("cancelled", "failed"):
                    update["status"] = "cancelled"
                    update.setdefault("error", "Cancelled by user.")
            if started is not None:
                update.update(
                    session_bytes=received,
                    session_bps=received / max(time.monotonic() - started, 0.001),
                )
            update["updated_at"] = datetime.now(timezone.utc).isoformat()
            job = job.model_copy(update=update)
            _atomic_write_json(job_file, job.model_dump_json(indent=2))

    try:
        if cancel_flag.exists():
            save({"status": "cancelled", "pid": os.getpid(), "error": "Cancelled by user."})
            return 1

        expected = job.authorization.get("plan_sha256")
        if expected and hashlib.sha256(raw_plan).hexdigest() != expected:
            save(
                {
                    "status": "failed",
                    "error": "Plan changed since authorization. Replan before starting.",
                }
            )
            return 1
        cfg_digest = job.authorization.get("config_sha256")
        if cfg_digest and hashlib.sha256(raw_config).hexdigest() != cfg_digest:
            save({"status": "failed", "error": "Job settings have changed"})
            return 1
        started = time.monotonic()
        runtime = dict(
            version=__version__,
            module=str(Path(__file__).resolve()),
            python=sys.executable,
            python_version=sys.version.split()[0],
            platform=sys.platform,
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        print(runtime, flush=True)
        save(
            {
                "status": "running",
                "pid": os.getpid(),
                "runtime": runtime,
                "error": None,
                "session_bytes": 0,
                "session_bps": 0,
                "completed_files": 0,
                "failed_files": 0,
            }
        )

        def on_bytes(n: int) -> None:
            nonlocal received
            received += n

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
            plan = DownloadPlan.model_validate_json(raw_plan)
            async with ESGFStacClient(
                node=config.node,
                proxy=config.proxy,
                timeout=config.connect_timeout,
            ) as stac:
                pause = jdir / "pause.flag"
                admission = asyncio.Event()

                def update_priority():
                    current = JobRecord.model_validate_json(job_file.read_bytes())
                    priorities = PRIORITIES[PRIORITIES.index(current.priority) + 1 :]
                    if priorities:
                        for marker in jobs_root.glob(
                            "*/job.json" if current.priority == "low" else "*/priority.flag"
                        ):
                            if marker.parent == jdir or not marker.is_file():
                                continue
                            try:
                                other = get_job(marker.parent.name, jobs_dir=jobs_root)
                            except (OSError, ValueError):
                                continue
                            if other.status == "running" and other.priority in priorities:
                                admission.clear()
                                return
                    admission.set()

                while True:
                    if pause.exists():
                        save({"status": "paused", "current_file": None})
                        while (
                            pause.exists()
                            and not cancel_flag.exists()
                            and not cancel_event.is_set()
                        ):
                            await asyncio.sleep(0.25)
                    if cancel_flag.exists() or cancel_event.is_set():
                        raise asyncio.CancelledError
                    update_priority()
                    with awake(config.keep_awake) as power:
                        runtime["keep_awake"] = power
                        save({"status": "running", "runtime": runtime})
                        download_task = asyncio.create_task(
                            download_plan(
                                plan,
                                config,
                                stac_client=stac,
                                on_progress=on_progress,
                                on_bytes=on_bytes,
                                admission=admission,
                                cancel_event=cancel_event,
                            )
                        )
                        paused = False
                        try:
                            while not download_task.done():
                                done, _ = await asyncio.wait([download_task], timeout=0.5)
                                if done:
                                    break
                                if pause.exists() or cancel_flag.exists():
                                    paused = pause.exists()
                                    download_task.cancel()
                                    break
                                update_priority()
                            report = await download_task
                            break
                        except asyncio.CancelledError:
                            if not paused or cancel_event.is_set() or cancel_flag.exists():
                                raise
                        finally:
                            if not download_task.done():
                                download_task.cancel()
                                await asyncio.gather(download_task, return_exceptions=True)
                            runtime["keep_awake"] = "released"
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
