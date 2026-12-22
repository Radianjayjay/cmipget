"""Run one isolated Linux transfer benchmark per process, without external network."""

import argparse
import asyncio
import hashlib
import json
import os
import resource
import tempfile
import time
from pathlib import Path

import httpx

from cmipget import DownloadConfig, download_plan
from tests.fixtures.plans import plan

BLOCK = b"x" * 16384


class Stream(httpx.AsyncByteStream):
    def __init__(self, length):
        self.length = length

    async def __aiter__(self):
        for pos in range(0, self.length, len(BLOCK)):
            yield BLOCK[: self.length - pos]


def counters():
    return {
        k: int(v)
        for k, v in (line.split(":") for line in Path("/proc/self/io").read_text().splitlines())
    }


async def run(root, mib, segmented):
    os.environ["CMIPGET_JOBS_DIR"] = str(root / "jobs")
    p = plan(root)
    size = mib * 1024**2
    h = hashlib.sha256()
    for _ in range(size // len(BLOCK)):
        h.update(BLOCK)
    p.files[0].size_bytes = p.total_bytes = p.bytes_to_download = size
    p.files[0].sha256 = h.hexdigest()

    def serve(req):
        if "range" not in req.headers:
            return httpx.Response(200, stream=Stream(size))
        a, b = map(int, req.headers["range"][6:].split("-"))
        return httpx.Response(
            206, headers={"Content-Range": f"bytes {a}-{b}/{size}"}, stream=Stream(b - a + 1)
        )

    cfg = DownloadConfig(segmented=segmented, segment_count=4, persist_host_stats=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        start = counters()
        cpu = time.process_time()
        t = time.monotonic()
        report = await download_plan(p, cfg, http_client=client)
        elapsed = time.monotonic() - t
        used = time.process_time() - cpu
        io = {k: v - start[k] for k, v in counters().items()}
    assert report.downloaded == 1 and report.results[0].sha256_verified
    assert Path(p.files[0].dest_path).stat().st_size == size
    print(
        json.dumps(
            dict(
                segmented=segmented,
                mib=mib,
                seconds=elapsed,
                cpu=used,
                peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                **io,
            )
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mib", type=int, default=64)
    parser.add_argument("--segmented", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        asyncio.run(run(Path(tmp).resolve(), args.mib, args.segmented))
