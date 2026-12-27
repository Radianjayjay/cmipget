import asyncio

import httpx
import pytest

from cmipget import (
    DownloadConfig,
    diagnose,
    download_plan,
)
from cmipget.jobs.journal import journal_path
from cmipget.transfer.bandwidth import _Budget
from tests.fixtures.plans import DATA, plan


async def test_automatic_retry_releases_slot(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("cmipget.transfer.scheduler._retry_delay", lambda *_: 0.1)

    def handler(req):
        calls.append(req.url.path)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=DATA)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await download_plan(
            plan(tmp_path, 2),
            DownloadConfig(concurrency=1, max_retries=0, recovery_rounds=1, solr_fallback=False),
            http_client=client,
        )
    assert calls == ["/0.nc", "/1.nc", "/0.nc"]
    assert report.downloaded == 2


async def test_blocks_and_adaptive_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("cmipget.transfer.segmented._BLOCK_SIZE", 1024)
    ranges = []

    def handler(req):
        a, b = map(int, req.headers["range"][6:].split("-"))
        ranges.append((a, b))
        return httpx.Response(
            206, headers={"Content-Range": f"bytes {a}-{b}/{len(DATA)}"}, content=DATA[a : b + 1]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await download_plan(
            plan(tmp_path),
            DownloadConfig(
                segmented=True, segment_count=2, segment_min_bytes=1, solr_fallback=False
            ),
            http_client=client,
        )
    assert len(ranges) == 13 and (tmp_path / "0.nc").read_bytes() == DATA
    limit = _Budget()
    with pytest.raises(httpx.ReadTimeout):
        async with limit.slot():
            raise httpx.ReadTimeout("")
    assert limit.limit == 2
    for _ in range(2):
        async with limit.slot():
            pass
    assert limit.limit == 3


async def test_stalled_headers_release_connection_and_resume(tmp_path):
    calls = 0

    async def handler(req):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(10)
        assert req.headers["range"] == "bytes=100-"
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes 100-{len(DATA) - 1}/{len(DATA)}"},
            content=DATA[100:],
        )

    (tmp_path / "0.nc.part").write_bytes(DATA[:100])
    cfg = DownloadConfig(
        stall_seconds=0.1,
        min_speed_bps=0,
        max_retries=1,
        solr_fallback=False,
        fallback_node_lookup=False,
        persist_host_stats=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r = await asyncio.wait_for(download_plan(plan(tmp_path), cfg, http_client=client), 3)
    assert calls == 2 and r.downloaded == 1 and r.total_bytes_downloaded == len(DATA) - 100
    assert diagnose(tmp_path)["rates"]["300"]["effective_bps"] == pytest.approx(
        (len(DATA) - 100) / 300
    )


async def test_admission_waits_for_higher_priority(tmp_path):
    gate = asyncio.Event()
    calls = []

    def handler(req):
        calls.append(req.url.path)
        gate.clear()
        return httpx.Response(200, content=DATA)

    gate.set()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(
            download_plan(
                plan(tmp_path, 2), DownloadConfig(concurrency=1), http_client=client, admission=gate
            )
        )
        for _ in range(100):
            if (tmp_path / "0.nc").exists():
                break
            await asyncio.sleep(0.01)
        assert calls == ["/0.nc"] and not task.done()
        gate.set()
        assert (await asyncio.wait_for(task, 3)).downloaded == 2


async def test_shared_rate_and_stream_metrics(tmp_path):
    import time

    from cmipget.web.api import snapshot

    release = asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield DATA[:2048]
            await release.wait()
            yield DATA[2048:]

    def handler(req):
        return httpx.Response(200, stream=Body())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        started = time.monotonic()
        task = asyncio.create_task(
            download_plan(
                plan(tmp_path, 2),
                DownloadConfig(rate_limit_kib=48, stall_seconds=1, min_speed_bps=10**8),
                http_client=client,
            )
        )
        try:
            for _ in range(80):
                await asyncio.sleep(0.01)
                if journal_path(tmp_path).exists():
                    data = snapshot(tmp_path, "", 0)["data"]
                    if sum(s["bytes"] for s in data["streams"]) == 4096:
                        break
            assert len(data["streams"]) == 2
            assert sum(s["bytes"] for s in data["streams"]) == 4096
            assert data["hosts"][0]["host"] == "node.example.org"
        finally:
            release.set()
            result = await task
        assert result.downloaded == 2
        assert time.monotonic() - started >= 0.48
        assert not diagnose(tmp_path)["streams"]


async def test_outage_bounds_tasks_and_resume(tmp_path, monkeypatch):
    from cmipget.transfer import scheduler as downloader

    checks = []
    started = asyncio.Event()
    monkeypatch.setattr(downloader, "_retry_delay", lambda *_: 1.0)

    def backoff(waiting):
        checks.append(waiting)
        if waiting:
            started.set()

    seen = set()

    async def request(req):
        if req.url.path not in seen and req.url.path != "/69.nc":
            seen.add(req.url.path)
            raise httpx.ReadTimeout("offline")
        return httpx.Response(200, content=DATA)

    cfg = DownloadConfig(
        concurrency=4,
        max_retries=0,
        recovery_rounds=1,
        solr_fallback=False,
        fallback_node_lookup=False,
        persist_host_stats=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(request)) as client:
        task = asyncio.create_task(
            download_plan(plan(tmp_path, 70), cfg, http_client=client, on_backoff=backoff)
        )
        try:
            await asyncio.wait_for(started.wait(), 10)
            assert len(seen) == 69
            assert (tmp_path / "69.nc").read_bytes() == DATA
            assert len(asyncio.all_tasks()) < 32
            assert diagnose(tmp_path)["states"]["RETRY_WAIT"] == 69
        finally:
            result = await asyncio.wait_for(task, 15)
        assert [f.filename for f in result.results] == [f"{i}.nc" for i in range(70)]
        assert result.downloaded == 70 and not checks[-1]


@pytest.mark.parametrize("recovery_rounds", [0, 5])
async def test_retry_uses_first_available_mirror(tmp_path, recovery_rounds):
    loop = asyncio.get_running_loop()
    calls = []
    queue = plan(tmp_path)
    queue.files[0].urls.append("https://slow.example.org/0.nc")

    def handler(request):
        host = request.url.host
        calls.append((host, loop.time()))
        if host == "node.example.org" and len(calls) > 1:
            return httpx.Response(200, content=DATA)
        delay = "1" if host == "node.example.org" else "300"
        return httpx.Response(429, headers={"Retry-After": delay})

    cfg = DownloadConfig(
        max_retries=1, recovery_rounds=recovery_rounds, solr_fallback=False,
        fallback_node_lookup=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await asyncio.wait_for(download_plan(queue, cfg, http_client=client), 5)
    assert report.downloaded == 1
    assert [host for host, _ in calls] == [
        "node.example.org", "slow.example.org", "node.example.org"
    ]
    assert calls[2][1] - calls[0][1] >= 1


async def test_restart_keeps_retry_after(tmp_path):
    calls = []

    def throttled(req):
        calls.append(req)
        return httpx.Response(429, headers={"Retry-After": "300"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(throttled)) as client:
        for concurrency in (1, 2):
            waiting = asyncio.Event()
            cfg = DownloadConfig(
                concurrency=concurrency,
                max_retries=0,
                recovery_rounds=1,
                solr_fallback=False,
                fallback_node_lookup=False,
            )
            task = asyncio.create_task(
                download_plan(
                    plan(tmp_path),
                    cfg,
                    http_client=client,
                    on_backoff=lambda value, event=waiting: event.set() if value else None,
                )
            )
            try:
                await asyncio.wait_for(waiting.wait(), 4)
                assert diagnose(tmp_path)["states"]["RETRY_WAIT"] == 1
                assert len(calls) == 1
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_slow_stream_with_bandwidth_limit(tmp_path):
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(6):
                await asyncio.sleep(0.06)
                yield DATA[i * 2048 : (i + 1) * 2048]

    cfg = DownloadConfig(
        max_retries=0,
        recovery_rounds=0,
        stall_seconds=0.15,
        min_speed_bps=100000,
        rate_limit_kib=10000,
        solr_fallback=False,
        fallback_node_lookup=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=Slow()))
    ) as client:
        result = await download_plan(plan(tmp_path), cfg, http_client=client)
    assert result.results[0].error_type == "_StallError"
