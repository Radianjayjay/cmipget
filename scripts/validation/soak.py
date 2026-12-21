"""Run a 72-hour offline worker soak with a stalled first response each cycle."""

import hashlib
import json
import os
import signal
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from cmipget.jobs.manager import get_job, start_job
from cmipget.models import DownloadConfig, DownloadPlan, PlannedFile, Query
from cmipget.validation.verify import verify_manifest

DATA = b"cmipget-test" * 65536


class Handler(BaseHTTPRequestHandler):
    requests = 0

    def do_GET(self):
        type(self).requests += 1
        offset = int(self.headers.get("Range", "bytes=0-")[6:-1])
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {offset}-{len(DATA) - 1}/{len(DATA)}")
        self.send_header("Content-Length", str(len(DATA) - offset))
        self.end_headers()
        if self.requests == 1:
            time.sleep(3)
            return
        self.wfile.write(DATA[offset:])


def run(root: Path, hours: float):
    root.mkdir(mode=0o700)
    os.environ["CMIPGET_CACHE_DIR"] = str(root / "cache")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        start = time.monotonic()
        cycle = 0
        while True:
            cycle += 1
            dest = root / "test.nc"
            dest.unlink(missing_ok=True)
            dest.with_suffix(".nc.part").write_bytes(DATA[:4096])
            Handler.requests = 0
            item = PlannedFile(
                project="cmip6",
                dataset_id="fixture",
                filename=dest.name,
                dest_path=str(dest),
                size_bytes=len(DATA),
                sha256=hashlib.sha256(DATA).hexdigest(),
                urls=[f"http://127.0.0.1:{server.server_port}/test.nc"],
            )
            plan = DownloadPlan(
                query=Query(project="cmip6"),
                output_dir=str(root),
                layout="flat",
                total_files=1,
                files_to_download=1,
                files_skipped=0,
                total_bytes=len(DATA),
                bytes_to_download=len(DATA),
                free_disk_bytes=10**9,
                disk_ok=True,
                exceeds_limit=False,
                files=[item],
            )
            cfg = DownloadConfig(
                stall_seconds=1,
                min_speed_bps=0,
                solr_fallback=False,
                fallback_node_lookup=False,
                persist_host_stats=False,
            )
            killed = False
            for expected in (len(DATA) - 4096, 0):
                job = start_job(plan, cfg, jobs_dir=root / "jobs")
                supervisor = job.pid
                deadline = time.monotonic() + 90
                while job.status in ("queued", "running") and time.monotonic() < deadline:
                    time.sleep(0.2)
                    job = get_job(job.job_id, jobs_dir=root / "jobs")
                    if (
                        sys.platform == "linux"
                        and cycle % 12 == 1
                        and expected
                        and not killed
                        and job.status == "running"
                        and job.pid
                        and job.pid != supervisor
                        and Handler.requests == 1
                    ):
                        # Only fault the child created by this isolated test.
                        args = Path(f"/proc/{job.pid}/cmdline").read_bytes().split(b"\0")
                        if b"--child" not in args or job.job_id.encode() not in args:
                            raise RuntimeError("Unexpected worker identity")
                        os.kill(job.pid, signal.SIGKILL)
                        killed = True
                if (
                    job.status != "completed"
                    or job.restarts != int(killed and bool(expected))
                    or job.session_bytes != expected
                    or Handler.requests != 2
                    or verify_manifest(root).ok != 1
                ):
                    raise RuntimeError(job.model_dump_json())
            elapsed = time.monotonic() - start
            print(
                json.dumps(
                    dict(
                        cycle=cycle,
                        killed_worker=killed,
                        elapsed=elapsed,
                        utc=time.time(),
                        passed=elapsed >= hours * 3600,
                    )
                ),
                flush=True,
            )
            if elapsed >= hours * 3600:
                return
            time.sleep(min(300, hours * 3600 - elapsed))


if __name__ == "__main__":

    def stopped(sig, frame):
        print(json.dumps(dict(signal=sig, utc=time.time(), passed=False)), flush=True)
        raise SystemExit(128 + sig)

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stopped)
    print(json.dumps(dict(pid=os.getpid(), utc=time.time(), python=sys.executable)), flush=True)
    try:
        run(Path(sys.argv[1]).resolve(), 72)
    except Exception:
        print(
            json.dumps(dict(utc=time.time(), passed=False, error=traceback.format_exc())),
            flush=True,
        )
        raise
