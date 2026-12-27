import asyncio
import sqlite3
from contextlib import closing

import httpx
import pytest

from cmipget import DownloadConfig, download_plan
from cmipget.jobs.journal import journal_path
from tests.fixtures.plans import DATA, plan


def _config(**overrides):
    values = dict(
        max_retries=0,
        fallback_node_lookup=False,
        solr_fallback=False,
        persist_host_stats=False,
        min_speed_bps=0,
    )
    values.update(overrides)
    return DownloadConfig(**values)


def _partial_response(request: httpx.Request, payload: bytes, start: int) -> httpx.Response:
    assert request.headers["Range"] == f"bytes={start}-"
    return httpx.Response(
        206,
        headers={"Content-Range": f"bytes {start}-{len(DATA) - 1}/{len(DATA)}"},
        content=payload,
    )


async def test_full_download_tracks_only_wire_bytes(tmp_path):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=DATA))
    ) as client:
        report = await download_plan(plan(tmp_path), _config(), http_client=client)

    result = report.results[0]
    assert result.status == "downloaded"
    assert result.bytes_downloaded == len(DATA)
    assert result.reused_bytes == result.wasted_bytes == 0


async def test_failed_partial_download_preserves_byte_provenance(tmp_path):
    reused = 100
    received = 50
    (tmp_path / "0.nc.part").write_bytes(DATA[:reused])

    class InterruptedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield DATA[reused : reused + received]
            raise httpx.RemoteProtocolError("connection lost")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                206,
                headers={
                    "Content-Range": f"bytes {reused}-{len(DATA) - 1}/{len(DATA)}"
                },
                stream=InterruptedBody(),
            )
        )
    ) as client:
        report = await download_plan(plan(tmp_path), _config(), http_client=client)

    result = report.results[0]
    assert result.status == "failed"
    assert result.bytes_downloaded == received
    assert result.reused_bytes == reused
    assert result.wasted_bytes == 0
    assert (tmp_path / "0.nc.part").read_bytes() == DATA[: reused + received]


async def test_scheduler_retry_preserves_wire_and_reuse_totals(tmp_path, monkeypatch):
    reused = 100
    received = 50
    (tmp_path / "0.nc.part").write_bytes(DATA[:reused])
    monkeypatch.setattr("cmipget.transfer.scheduler._retry_delay", lambda *_: 0)
    calls = 0

    class InterruptedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield DATA[reused : reused + received]
            raise httpx.RemoteProtocolError("connection lost")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        start = reused if calls == 1 else reused + received
        headers = {"Content-Range": f"bytes {start}-{len(DATA) - 1}/{len(DATA)}"}
        if calls == 1:
            return httpx.Response(206, headers=headers, stream=InterruptedBody())
        return _partial_response(request, DATA[start:], start)

    cfg = _config(recovery_rounds=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await download_plan(plan(tmp_path), cfg, http_client=client)

    result = report.results[0]
    assert result.status == "downloaded" and calls == 2
    assert result.bytes_downloaded == len(DATA) - reused
    assert result.reused_bytes == reused
    assert result.wasted_bytes == 0


async def test_direct_range_resume_preserves_preexisting_provenance(tmp_path, monkeypatch):
    from cmipget.transfer.ranges import RangeFile

    monkeypatch.setattr("cmipget.transfer.segmented._DIRECT_MIN", 1)
    queue = plan(tmp_path)
    item = queue.files[0]
    dest = tmp_path / item.filename
    half = len(DATA) // 2
    with RangeFile(dest, len(DATA), item.sha256, 2) as direct:
        with direct.path.open("r+b") as partial:
            partial.write(DATA[: half + 10])
        direct.save(0, half)
        direct.save(1, 10)

    def serve(request: httpx.Request) -> httpx.Response:
        start, end = map(int, request.headers["Range"][6:].split("-"))
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(DATA)}"},
            content=DATA[start : end + 1],
        )

    cfg = _config(segmented=True, segment_count=2, segment_min_bytes=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        report = await download_plan(queue, cfg, http_client=client)

    result = report.results[0]
    assert result.status == "downloaded"
    assert result.bytes_downloaded == half - 10
    assert result.reused_bytes == half + 10
    assert result.wasted_bytes == 0
    assert (tmp_path / item.filename).read_bytes() == DATA


async def test_range_restart_does_not_count_discarded_partial_as_reused(tmp_path):
    (tmp_path / "0.nc.part").write_bytes(DATA[:100])

    def ignore_range(request: httpx.Request) -> httpx.Response:
        assert request.headers["Range"] == "bytes=100-"
        return httpx.Response(200, content=DATA)

    async with httpx.AsyncClient(transport=httpx.MockTransport(ignore_range)) as client:
        report = await download_plan(plan(tmp_path), _config(), http_client=client)

    result = report.results[0]
    assert result.status == "downloaded"
    assert result.bytes_downloaded == len(DATA)
    assert result.reused_bytes == result.wasted_bytes == 0
    assert (tmp_path / "0.nc").read_bytes() == DATA


async def test_simultaneous_reuse_and_waste_are_not_netted(tmp_path):
    """CE-10: equal retained and discarded bytes must not cancel each other."""
    half = len(DATA) // 2
    retained = tmp_path / f"0.nc.part.0-{half - 1}.seg"
    restarted = tmp_path / f"0.nc.part.{half}-{len(DATA) - 1}.seg"
    retained.write_bytes(DATA[:half])
    calls = 0

    class OversizedPartialBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield DATA[half:]
            # Simulate an externally damaged partial after a dropped response. The
            # next attempt must discard the received bytes before restarting it.
            with restarted.open("ab") as partial:
                partial.write(b"x")
            raise httpx.RemoteProtocolError("connection lost")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        headers = {"Content-Range": f"bytes {half}-{len(DATA) - 1}/{len(DATA)}"}
        if calls == 1:
            return httpx.Response(206, headers=headers, stream=OversizedPartialBody())
        return httpx.Response(206, headers=headers, content=DATA[half:])

    cfg = _config(segmented=True, segment_count=2, segment_min_bytes=1, max_retries=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await download_plan(plan(tmp_path), cfg, http_client=client)

    result = report.results[0]
    assert result.status == "downloaded"
    assert calls == 2
    assert result.bytes_downloaded == len(DATA)
    assert result.reused_bytes == half
    assert result.wasted_bytes == half
    with closing(sqlite3.connect(journal_path(tmp_path))) as db:
        sample = db.execute("SELECT sum(received), sum(completed) FROM samples").fetchone()
        assert sample == (len(DATA), half)
    assert result.reused_bytes + result.bytes_downloaded == len(DATA) + result.wasted_bytes
    assert (tmp_path / "0.nc").read_bytes() == DATA


async def test_cancel_then_resume_counts_saved_bytes_as_preexisting(tmp_path):
    reused = 100

    class CancelBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield DATA[:reused]
            raise asyncio.CancelledError

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, stream=CancelBody())
        )
    ) as client:
        with pytest.raises(asyncio.CancelledError):
            await download_plan(
                plan(tmp_path), _config(), http_client=client
            )

    assert (tmp_path / "0.nc.part").read_bytes() == DATA[:reused]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: _partial_response(request, DATA[reused:], reused)
        )
    ) as client:
        report = await download_plan(plan(tmp_path), _config(), http_client=client)

    result = report.results[0]
    assert result.status == "downloaded"
    assert result.bytes_downloaded == len(DATA) - reused
    assert result.reused_bytes == reused
    assert result.wasted_bytes == 0


async def test_postprocessing_does_not_change_transfer_accounting(tmp_path):
    reused = 100
    (tmp_path / "0.nc.part").write_bytes(DATA[:reused])

    class Trim:
        async def process(self, path, _item):
            path.write_bytes(b"trim")
            return path

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: _partial_response(request, DATA[reused:], reused)
        )
    ) as client:
        report = await download_plan(
            plan(tmp_path), _config(), http_client=client, post_processor=Trim()
        )

    result = report.results[0]
    assert result.status == "downloaded"
    assert result.size_bytes == 4
    assert result.bytes_downloaded == len(DATA) - reused
    assert result.reused_bytes == reused
    assert result.wasted_bytes == 0
