from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import httpx

from tests.fixtures.http_server import _RangeFixtureServer

_SPEC = importlib.util.spec_from_file_location(
    "bench_segments", Path(__file__).parents[2] / "scripts" / "benchmark" / "bench_segments.py"
)
assert _SPEC and _SPEC.loader
bench = importlib.util.module_from_spec(_SPEC)
sys.modules["bench_segments"] = bench
_SPEC.loader.exec_module(bench)


async def test_bench_run_group_covers_file_with_disjoint_ranges() -> None:
    payload = bytes(range(256)) * 256  # 64 KB
    with _RangeFixtureServer({"/f.nc": payload}) as srv:
        async with httpx.AsyncClient() as client:
            url = f"{srv.base_url}/f.nc"
            assert await bench.probe_size(client, url) == len(payload)
            srv.requests.clear()
            ok, total, wall = await bench.run_group(client, url, len(payload), 4, window=5.0)
            assert ok == 4 and total == len(payload) and wall > 0
            ranges = sorted(r for _, r in srv.requests if r and r != "bytes=0-0")
            assert ranges == [
                "bytes=0-16383",
                "bytes=16384-32767",
                "bytes=32768-49151",
                "bytes=49152-65535",
            ]
