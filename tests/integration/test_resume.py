import asyncio

import httpx
import pytest

from cmipget import (
    DownloadConfig,
    download_plan,
)
from tests.fixtures.plans import DATA, plan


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
async def test_segment_if_range_mismatch(tmp_path, reply):
    from cmipget.transfer.errors import _ChecksumError, _RangeUnsupportedError
    from cmipget.transfer.segmented import _download_segmented

    item = plan(tmp_path).files[0]
    half = len(DATA) // 2
    dest = tmp_path / item.filename
    (tmp_path / f"0.nc.part.0-{half - 1}.seg").write_bytes(DATA[:half])
    partial = tmp_path / f"0.nc.part.{half}-{len(DATA) - 1}.seg"
    partial.write_bytes(DATA[half : half + 10])
    cache = {item.urls[0]: '"old"'}
    requests = []

    def handler(req):
        requests.append(req.headers.get("If-Range"))
        assert req.headers["Range"] == f"bytes={half + 10}-{len(DATA) - 1}"
        if req.headers.get("If-Range") or reply == "ignored":
            return httpx.Response(200, content=b"x" * len(DATA))
        start = half + 10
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
            assert part.read_bytes() == DATA and received == half - 10
            assert cache[item.urls[0]] == '"new"'
        else:
            with pytest.raises(_ChecksumError if reply == "changed" else _RangeUnsupportedError):
                await transfer()
            assert not dest.exists() and not (tmp_path / "0.nc.part").exists()
            if reply != "changed":
                assert partial.read_bytes() == DATA[half : half + 10]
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
