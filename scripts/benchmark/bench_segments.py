"""Measure aggregate Range throughput at different segment counts via one httpx pool.

Run with the project venv (certifi TLS, keep-alive), e.g. on the Group server:
    .venv/bin/python scripts/benchmark/bench_segments.py URL --size 7790000000 --segments 1,8,12,16

Absolute MB/s from this script is comparable to production cmipget runs; the old
curl -k numbers in docs/benchmarks/segmented-download-benchmark.md are not.
"""

from __future__ import annotations

import argparse
import asyncio
import time

import httpx


async def probe_size(client: httpx.AsyncClient, url: str) -> int:
    async with client.stream("GET", url, headers={"Range": "bytes=0-0"}) as resp:
        resp.raise_for_status()
        if resp.status_code != 206:
            raise SystemExit(f"Server ignores Range (HTTP {resp.status_code}); cannot benchmark.")
        total = resp.headers.get("Content-Range", "").rsplit("/", 1)[-1]
        await resp.aread()
    if not total.isdigit():
        raise SystemExit("Server returned unknown total size; pass --size explicitly.")
    return int(total)


async def run_group(
    client: httpx.AsyncClient, url: str, size: int, segs: int, window: float
) -> tuple[int, int, float]:
    """Download `segs` disjoint ranges for `window` seconds; return (ok, total_bytes, wall)."""
    seg_size = size // segs
    deadline = time.monotonic() + window
    results: list[tuple[bool, int]] = []

    async def fetch(idx: int) -> None:
        start = idx * seg_size
        end = size - 1 if idx == segs - 1 else (idx + 1) * seg_size - 1
        got = 0
        ok = True
        try:
            async with client.stream("GET", url, headers={"Range": f"bytes={start}-{end}"}) as resp:
                resp.raise_for_status()
                if resp.status_code != 206:
                    ok = False
                async for chunk in resp.aiter_bytes(chunk_size=256 * 1024):
                    got += len(chunk)
                    if time.monotonic() >= deadline:
                        break
        except httpx.HTTPError:
            ok = False
        results.append((ok, got))

    t0 = time.monotonic()
    await asyncio.gather(*(fetch(idx) for idx in range(segs)))
    wall = time.monotonic() - t0
    return sum(ok for ok, _ in results), sum(got for _, got in results), wall


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--size", type=int, default=0, help="file size in bytes (default: probe)")
    parser.add_argument("--segments", default="1,8,12,16")
    parser.add_argument("--window", type=float, default=60.0, help="seconds per group")
    parser.add_argument("--pause", type=float, default=5.0, help="seconds between groups")
    args = parser.parse_args()
    seg_list = [int(s) for s in args.segments.split(",")]
    if any(s < 1 for s in seg_list) or args.window < 20:
        raise SystemExit("segments must be >= 1 and window >= 20s (TLS warmup).")

    max_conns = max(seg_list) + 4
    limits = httpx.Limits(max_connections=max_conns, max_keepalive_connections=max_conns)
    timeout = httpx.Timeout(connect=20.0, read=90.0, write=30.0, pool=30.0)
    async with httpx.AsyncClient(
        follow_redirects=True,
        limits=limits,
        timeout=timeout,
        headers={"User-Agent": "cmipget-bench"},
    ) as client:
        size = args.size or await probe_size(client, args.url)
        print(f"file size: {size / 1e9:.2f} GB, window {args.window:.0f}s per group", flush=True)
        baseline = 0.0
        for segs in seg_list:
            if segs > size:
                raise SystemExit(f"segments={segs} exceeds file size {size}.")
            ok, total, wall = await run_group(client, args.url, size, segs, args.window)
            agg = total / wall / 1e6
            baseline = baseline or agg
            print(
                f"segs={segs:2d} ok={ok}/{segs} bytes={total / 1e6:8.1f}MB "
                f"wall={wall:5.1f}s agg={agg:6.2f}MB/s rel={agg / baseline:5.2f}x",
                flush=True,
            )
            await asyncio.sleep(args.pause)


if __name__ == "__main__":
    asyncio.run(main())
