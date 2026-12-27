import asyncio
import tempfile
from pathlib import Path

import httpx
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cmipget import (
    DownloadConfig,
    download_plan,
)
from tests.fixtures.plans import DATA, plan


async def test_pause_during_rate_limit_checkpoints_received_chunk(tmp_path):
    from cmipget.transfer.bandwidth import _pacer
    from cmipget.transfer.http import _stream_to_file
    from cmipget.transfer.ranges import RangeFile

    waiting = asyncio.Event()

    class PausedPacer:
        async def consume(self, size):
            waiting.set()
            await asyncio.Event().wait()

    payload = DATA[100:411]
    dest = tmp_path / "0.nc"

    def serve(request):
        return httpx.Response(
            206, content=payload, headers={"Content-Range": f"bytes 100-410/{len(DATA)}"}
        )

    with RangeFile(dest, len(DATA), "a" * 64, 2) as pair:
        with pair.path.open("r+b") as partial:
            partial.write(DATA[:100])
        pair.save(0, 100)
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            token = _pacer.set(PausedPacer())
            try:
                task = asyncio.create_task(_stream_to_file(
                    client, "https://node.example.org/0.nc", pair.path,
                    headers={"Range": "bytes=100-410"}, append=False, expected_start=100,
                    expected_end=410, expected_total=len(DATA), require_206=True,
                    position=100, min_speed_bps=0, stall_seconds=5, cancel_event=None,
                    checkpoint=lambda n: pair.save(0, 100 + n),
                ))
                await asyncio.wait_for(waiting.wait(), 2)
            finally:
                _pacer.reset(token)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled()
    with RangeFile(dest, len(DATA), "a" * 64, 2) as resumed:
        assert resumed.offset(0, len(DATA) // 2) == 411
        assert resumed.path.read_bytes()[:411] == DATA[:411]


@pytest.mark.parametrize("suffix", [".part", ".part.0-6143.seg"])
async def test_no_checksum_restarts_unknown_version(tmp_path, suffix):
    saved = plan(tmp_path)
    saved.files[0].sha256 = None
    (tmp_path / ("0.nc" + suffix)).write_bytes(b"x" * (len(DATA) // 2))

    def serve(req):
        assert "range" not in req.headers
        return httpx.Response(200, content=DATA)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        cfg = DownloadConfig(segmented=True, segment_min_bytes=1, segment_count=2)
        assert (await download_plan(saved, cfg, http_client=client)).downloaded == 1
    assert (tmp_path / "0.nc").read_bytes() == DATA


async def test_merge_cancellation_holds_lease(tmp_path, monkeypatch):
    import threading

    import cmipget.transfer.segmented as dl
    from cmipget.jobs.journal import Journal

    entered = threading.Event()
    release = threading.Event()
    merge = dl._merge_and_hash_segments

    def paused(*args):
        entered.set()
        assert release.wait(5)
        return merge(*args)

    def serve(req):
        a, b = map(int, req.headers["range"][6:].split("-"))
        return httpx.Response(
            206, headers={"Content-Range": f"bytes {a}-{b}/{len(DATA)}"}, content=DATA[a : b + 1]
        )

    monkeypatch.setattr(dl, "_merge_and_hash_segments", paused)
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        cfg = DownloadConfig(segmented=True, segment_min_bytes=1, segment_count=2)
        task = asyncio.create_task(download_plan(plan(tmp_path), cfg, http_client=client))
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        try:
            await asyncio.sleep(0.05)
            assert not task.done()
            with pytest.raises(RuntimeError, match="Cannot lock"):
                Journal(tmp_path, plan(tmp_path))
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not (tmp_path / "0.nc.part").exists()
    assert len(list(tmp_path.glob("*.seg"))) == 2
    assert not list(tmp_path.glob("*.merge"))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("redownload"))
    ) as client:
        assert (await download_plan(plan(tmp_path), cfg, http_client=client)).downloaded == 1
    assert (tmp_path / "0.nc").read_bytes() == DATA


async def test_keep_segments_on_transient_range_failure(tmp_path):
    p = plan(tmp_path)
    half = len(DATA) // 2
    saved = tmp_path / f"0.nc.part.0-{half - 1}.seg"
    saved.write_bytes(DATA[:half])

    def handler(req):
        assert req.headers["range"] == f"bytes={half}-{len(DATA) - 1}"
        return httpx.Response(200, content=DATA)

    cfg = DownloadConfig(
        segmented=True,
        segment_min_bytes=1,
        segment_count=2,
        max_retries=0,
        fallback_node_lookup=False,
        solr_fallback=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await download_plan(p, cfg, http_client=client)
    assert report.failed == 1 and saved.read_bytes() == DATA[:half]


@pytest.mark.parametrize("reply", ["valid", "changed", "ignored", "malformed"])
@settings(max_examples=12, deadline=None, derandomize=True)
@example(saved=10)
@given(saved=st.integers(min_value=1, max_value=len(DATA) // 2 - 1))
async def test_segment_if_range_mismatch(reply, saved):
    with tempfile.TemporaryDirectory() as directory:
        await _check_if_range_mismatch(Path(directory), reply, saved)


async def _check_if_range_mismatch(tmp_path, reply, saved):
    from cmipget.transfer.errors import _ChecksumError, _RangeUnsupportedError
    from cmipget.transfer.segmented import _download_segmented

    item = plan(tmp_path).files[0]
    half = len(DATA) // 2
    dest = tmp_path / item.filename
    (tmp_path / f"0.nc.part.0-{half - 1}.seg").write_bytes(DATA[:half])
    partial = tmp_path / f"0.nc.part.{half}-{len(DATA) - 1}.seg"
    partial.write_bytes(DATA[half : half + saved])
    cache = {item.urls[0]: '"old"'}
    requests = []

    def handler(req):
        requests.append(req.headers.get("If-Range"))
        assert req.headers["Range"] == f"bytes={half + saved}-{len(DATA) - 1}"
        if req.headers.get("If-Range") or reply == "ignored":
            return httpx.Response(200, content=b"x" * len(DATA))
        start = half + saved
        payload = DATA[start:] if reply != "changed" else b"x" * (len(DATA) - start)
        cr = f"bytes {start}-{len(DATA) - 1}/{len(DATA)}"
        return httpx.Response(
            206,
            headers={"ETag": '"new"', "Content-Range": cr if reply != "malformed" else "bad"},
            content=payload,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:

        async def transfer():
            return await _download_segmented(
                client,
                item.urls,
                item,
                dest,
                DownloadConfig(segment_count=2, max_retries=0),
                None,
                if_range_cache=cache,
            )

        if reply == "valid":
            part, received, _ = await transfer()
            assert part.read_bytes() == DATA and received == half - saved
            assert cache[item.urls[0]] == '"new"'
        else:
            with pytest.raises(_ChecksumError if reply == "changed" else _RangeUnsupportedError):
                await transfer()
            assert not dest.exists() and not (tmp_path / "0.nc.part").exists()
            if reply != "changed":
                assert partial.read_bytes() == DATA[half : half + saved]
                assert not cache
    assert requests == ['"old"', None]


def test_segment_cleanup_ignores_unrelated_files(tmp_path):
    from cmipget.transfer.common import _cleanup_segments

    dest = tmp_path / "tas[1].nc"
    segment = tmp_path / "tas[1].nc.part.0-199.seg"
    segment.write_bytes(DATA)
    others = ["tas[1].nc.part.notes.seg", "tas[1].nc.part.9-0.seg", "tas1.nc.part.0-199.seg"]
    for filename in others:
        (tmp_path / filename).write_bytes(DATA)
    _cleanup_segments(dest)
    assert not segment.exists()
    for filename in others:
        assert (tmp_path / filename).read_bytes() == DATA


async def test_cancel_event_interrupts_blocked_response_and_flushes_partial(tmp_path):
    from cmipget.transfer.errors import _CancelledError

    waiting, cancel = asyncio.Event(), asyncio.Event()

    class BlockedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield DATA[:100]
            waiting.set()
            await asyncio.Event().wait()

    transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=BlockedBody()))
    async with httpx.AsyncClient(transport=transport) as client:
        task = asyncio.create_task(
            download_plan(plan(tmp_path), DownloadConfig(), http_client=client, cancel_event=cancel)
        )
        await asyncio.wait_for(waiting.wait(), 2)
        cancel.set()
        with pytest.raises(_CancelledError):
            await asyncio.wait_for(task, 1)
    assert (tmp_path / "0.nc.part").read_bytes() == DATA[:100]
