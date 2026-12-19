"""Run a 72-hour offline worker soak with a stalled first response each cycle."""

import hashlib
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from cmipget.jobs import get_job, start_job
from cmipget.models import DownloadConfig, DownloadPlan, PlannedFile, Query
from cmipget.planner import verify_manifest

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
            for expected in (len(DATA) - 4096, 0):
                job = start_job(plan, cfg, jobs_dir=root / "jobs")
                deadline = time.monotonic() + 90
                while job.status in ("queued", "running") and time.monotonic() < deadline:
                    time.sleep(0.5)
                    job = get_job(job.job_id, jobs_dir=root / "jobs")
                if (
                    job.status != "completed"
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
    run(Path(sys.argv[1]).resolve(), 72)
