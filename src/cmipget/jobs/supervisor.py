from __future__ import annotations

import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from cmipget.core.filesystem import file_lock
from cmipget.core.storage import _atomic_write_json
from cmipget.jobs.manager import _job_dir
from cmipget.models import JobRecord


def main() -> int:
    if len(sys.argv) < 3:
        return 2
    job_id, root = sys.argv[1], Path(sys.argv[2])
    if sys.argv[3:] == ["--child"]:
        import asyncio

        from cmipget.jobs.worker import _run_worker

        return asyncio.run(_run_worker(job_id, root))

    # Keep a detached parent alive across hard worker exits. A handled error,
    # cancellation or failed checksum is terminal and must not trigger a restart.
    jdir = _job_dir(root, job_id)
    path = jdir / "job.json"
    for attempt in range(4):
        if (jdir / "cancel.flag").exists():
            return 1
        result = subprocess.run(
            [sys.executable, "-m", "cmipget._job_worker", job_id, str(root), "--child"]
        )
        with file_lock(jdir / ".job.lock"):
            job = JobRecord.model_validate_json(path.read_bytes())
            if job.status not in ("queued", "running", "paused") or (jdir / "cancel.flag").exists():
                return result.returncode
            print(f"Unexpected worker exit {result.returncode}, attempt {attempt + 1}", flush=True)
            job.updated_at = datetime.now(timezone.utc).isoformat()
            job.pid = None
            if attempt == 3:
                job.status = "failed"
                job.error = f"Worker exited with {result.returncode} after three restarts"
            else:
                job.restarts += 1
                job.waiting_for = "restart"
            _atomic_write_json(path, job.model_dump_json(indent=2))
        if attempt < 3:
            time.sleep(2**attempt)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
