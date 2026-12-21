from __future__ import annotations

import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cmipget.models import (
    DatasetRecord,
    DownloadConfig,
    FileAsset,
    PlannedFile,
    Query,
    SearchResult,
)
from cmipget.output.exporter import export_plan
from cmipget.planning.layout import resolve_dest_path
from cmipget.planning.planner import build_plan
from cmipget.transfer.errors import InsufficientDiskSpaceError
from cmipget.transfer.scheduler import download_plan
from cmipget.validation.verify import verify_manifest
from tests.fixtures.http_server import _make_dataset, _RangeFixtureServer


@pytest.mark.asyncio
async def test_single_resume_segmented_mirror_stall_and_postprocess(tmp_path: Path) -> None:
    payload = b"CMIP7-NETCDF-DATA-" * 4096  # ~73 KB
    fname = "tas_tavg-h2m-hxy-u_mon_glb_gn_M1_historical_r1i1p1f1_200001-201412.nc"
    with _RangeFixtureServer(
        {
            f"/ok/{fname}": payload,
            f"/no_range/{fname}": payload,
            f"/corrupt_once/{fname}": payload,
            f"/slow/{fname}": payload,
        },
        slow_paths={f"/slow/{fname}"},
        ignore_range_paths={f"/no_range/{fname}"},
        corrupt_once_paths={f"/corrupt_once/{fname}"},
    ) as srv:
        q = Query(project="cmip7", years="2005-2010")

        # 1. Deterministic 404 makes 1 attempt (not max_retries+1), then resumes on alternate URL
        ds = _make_dataset(
            f"{srv.base_url}/missing/{fname}",
            payload,
            fname,
            alt=[f"{srv.base_url}/ok/{fname}"],
        )
        sr = SearchResult(query=q, total_matched=1, returned=1, datasets=[ds])
        out1 = tmp_path / "single"
        plan1 = build_plan(q, sr, out1, layout="compact", max_total_gb=1.0)
        dest1 = Path(plan1.files[0].dest_path)
        dest1.parent.mkdir(parents=True, exist_ok=True)
        dest1.with_name(dest1.name + ".part").write_bytes(payload[:10000])

        progress_events: list[tuple[int, int]] = []
        rep1 = await download_plan(
            plan1,
            DownloadConfig(max_retries=2),
            on_progress=lambda c, _t, bd, tb, _f: progress_events.append((c, bd)),
        )
        assert rep1.downloaded == 1 and rep1.failed == 0
        assert dest1.read_bytes() == payload
        missing_reqs = [p for p, _ in srv.requests if p == f"/missing/{fname}"]
        assert len(missing_reqs) == 1
        assert any(rng == "bytes=10000-" for _, rng in srv.requests)
        assert progress_events[-1][1] == len(payload)

        # 2. Verify manifest ok (including after directory relocation), then detect corruption
        assert verify_manifest(out1).ok == 1
        relocated = tmp_path / "single_relocated"
        relocated.mkdir(parents=True)
        rel_dest = relocated / dest1.relative_to(out1.resolve())
        rel_dest.parent.mkdir(parents=True, exist_ok=True)
        rel_dest.write_bytes(dest1.read_bytes())
        (relocated / "manifest.json").write_text(
            (out1 / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8"
        )
        assert verify_manifest(relocated).ok == 1
        dest1.write_bytes(b"corrupted" + payload[9:])
        assert verify_manifest(out1).results[0].status == "checksum_mismatch"

        # 3. Checksum mismatch recovery on /corrupt_once/
        ds_c = _make_dataset(f"{srv.base_url}/corrupt_once/{fname}", payload, fname)
        plan_c = build_plan(
            q, SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_c]), tmp_path / "c"
        )
        rep_c = await download_plan(plan_c, DownloadConfig(max_retries=1))
        assert rep_c.downloaded == 1 and Path(plan_c.files[0].dest_path).read_bytes() == payload

        # 4. Stall detection recovery (/slow/ -> /ok/)
        ds_s = _make_dataset(
            f"{srv.base_url}/slow/{fname}",
            payload,
            fname,
            alt=[f"{srv.base_url}/ok/{fname}"],
        )
        plan_s = build_plan(
            q, SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_s]), tmp_path / "s"
        )
        rep_s = await download_plan(
            plan_s, DownloadConfig(max_retries=0, min_speed_bps=500_000, stall_seconds=0.1)
        )
        assert rep_s.downloaded == 1 and rep_s.results[0].url_used.endswith(f"/ok/{fname}")

        # 5. Segmented Range download & range-named .seg resume + fallback on /no_range/
        srv.requests.clear()
        out2 = tmp_path / "segmented"
        ds2 = _make_dataset(f"{srv.base_url}/ok/{fname}", payload, fname)
        plan2 = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds2]),
            out2,
            layout="flat",
        )
        rep2 = await download_plan(
            plan2, DownloadConfig(segmented=True, segment_min_bytes=1024, segment_count=4)
        )
        assert rep2.downloaded == 1 and Path(plan2.files[0].dest_path).read_bytes() == payload
        range_reqs = [rng for _, rng in srv.requests if rng and rng != "bytes=0-0"]
        assert len(range_reqs) == 4
        assert not list(out2.glob("*.part*"))

        # Tiny file < segment_count safely uses single-stream
        tiny_ds = _make_dataset(f"{srv.base_url}/ok/{fname}", payload, fname)
        tiny_plan = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[tiny_ds]),
            tmp_path / "no_range",
            layout="flat",
        )
        # /no_range/ returns 200 on probe -> cleanly falls back to single stream
        ds_nr = _make_dataset(f"{srv.base_url}/no_range/{fname}", payload, fname)
        plan_nr = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_nr]),
            tmp_path / "no_range",
            layout="flat",
        )
        rep_nr = await download_plan(
            plan_nr, DownloadConfig(segmented=True, segment_min_bytes=1024, segment_count=4)
        )
        assert rep_nr.downloaded == 1

        # Tiny < segment_count directly falls back without crashing
        small_data = b"hi"
        ds_tiny = _make_dataset(f"{srv.base_url}/ok/{fname}", small_data, fname)
        with _RangeFixtureServer({f"/tiny/{fname}": small_data}) as srv_t:
            ds_tiny = _make_dataset(f"{srv_t.base_url}/tiny/{fname}", small_data, fname)
            plan_tiny = build_plan(
                q,
                SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_tiny]),
                tmp_path / "tiny",
                layout="flat",
            )
            rep_tiny = await download_plan(
                plan_tiny, DownloadConfig(segmented=True, segment_min_bytes=1, segment_count=4)
            )
            assert rep_tiny.downloaded == 1
            assert Path(plan_tiny.files[0].dest_path).read_bytes() == b"hi"

        # 6. PostProcessor updates manifest size & sha256 so verify_manifest passes
        class TrimProcessor:
            async def process(self, file_path: Path, _item: PlannedFile) -> Path:
                file_path.write_bytes(b"trimmed-data")
                return file_path

        out_pp = tmp_path / "pp"
        plan_pp = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds2]),
            out_pp,
            layout="flat",
        )
        rep_pp = await download_plan(plan_pp, DownloadConfig(), post_processor=TrimProcessor())
        assert rep_pp.downloaded == 1
        assert verify_manifest(out_pp).ok == 1

        # 7. Exporter & guards
        assert srv.base_url in export_plan(plan2, "urls")
        assert "checksum=sha-256=" in export_plan(plan2, "aria2c")
        assert "wget -c -O" in export_plan(plan2, "wget")
        assert "globus.org" in export_plan(plan2, "globus")
        assert (
            build_plan(
                q,
                SearchResult(query=q, total_matched=1, returned=1, datasets=[ds2]),
                tmp_path / "lim",
                max_total_gb=0.00001,
            ).exceeds_limit
            is True
        )
        with pytest.raises(InsufficientDiskSpaceError):
            await download_plan(tiny_plan.model_copy(update={"disk_ok": False}))


@pytest.mark.asyncio
async def test_security_symlinks_segment_range_and_postprocess_cleanup(tmp_path: Path) -> None:
    import httpx

    # Intra-dir symlink rejection in resolve_dest_path & exporter symlink guard
    q = Query(project="cmip7")
    ds = _make_dataset("https://example.org/a.nc", b"abc", "a.nc")
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    (sym_dir / "manifest.json").write_text("{}", encoding="utf-8")
    (sym_dir / "a.nc").symlink_to(sym_dir / "manifest.json")
    with pytest.raises(ValueError, match="symlink"):
        resolve_dest_path(sym_dir, "flat", ds, ds.files[0])

    exp_target = tmp_path / "secret.txt"
    exp_target.write_text("keep", encoding="utf-8")
    exp_link = tmp_path / "dl.sh"
    exp_link.symlink_to(exp_target)
    plan_exp = build_plan(
        q, SearchResult(query=q, total_matched=0, returned=0, datasets=[]), tmp_path
    )
    with pytest.raises(ValueError, match="symlink"):
        export_plan(plan_exp, "wget", output_path=exp_link)

    # Segmented cur==0 rejects bogus Content-Range (no silent corruption when sha256 is None)
    # and fallback to single-stream retains max_retries=1 on transient 503.
    payload = b"ABCD" * 512  # 2048 B
    seen_fallback = 0

    def seg_handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_fallback
        u = str(request.url)
        rng = request.headers.get("range", "")
        if "/badseg/" in u:
            if rng == "bytes=0-0":
                return httpx.Response(
                    206, content=b"A", headers={"Content-Range": "bytes 0-0/2048"}
                )
            # Bogus 0-511 on every segment -> fallback -> 503 -> retry -> ok
            if rng:
                return httpx.Response(
                    206,
                    content=payload[:512],
                    headers={"Content-Range": "bytes 0-511/2048"},
                )
            seen_fallback += 1
            if seen_fallback == 1:
                return httpx.Response(503)
            return httpx.Response(200, content=payload)
        return httpx.Response(404)

    ds_seg = DatasetRecord(
        id="ds-seg",
        project="cmip7",
        files=[
            FileAsset(
                filename="seg.nc",
                href="https://node.example.org/badseg/seg.nc",
                size_bytes=len(payload),
                sha256=None,
            )
        ],
    )
    out_seg = tmp_path / "seg_fix"
    plan_seg = build_plan(
        q, SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_seg]), out_seg
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(seg_handler)) as hc:
        rep = await download_plan(
            plan_seg,
            DownloadConfig(segmented=True, segment_min_bytes=1024, segment_count=4, max_retries=1),
            http_client=hc,
        )
    assert rep.downloaded == 1 and seen_fallback == 2
    assert Path(rep.results[0].dest_path).read_bytes() == payload

    # PostProcessor failure cleans up dest so next plan doesn't falsely skip_verified
    class BoomProcessor:
        async def process(self, _path: Path, _item: PlannedFile) -> Path:
            raise RuntimeError("crop failed")

    with _RangeFixtureServer({"/ok/p.nc": payload}) as srv:
        ds_p = _make_dataset(f"{srv.base_url}/ok/p.nc", payload, "p.nc")
        out_p = tmp_path / "pp_fail"
        p_plan = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_p]),
            out_p,
            layout="flat",
        )
        rep_fail = await download_plan(
            p_plan, DownloadConfig(max_retries=0), post_processor=BoomProcessor()
        )
        assert rep_fail.failed == 1
        assert not (out_p / "p.nc").exists()


@pytest.mark.asyncio
async def test_multi_mirror_segmented_and_stall_failover(tmp_path: Path) -> None:
    payload = b"MULTI-MIRROR-SEGMENT-" * 512
    fname = "tas_Amon_M1_historical_r1i1p1f1_gn_200001-200412.nc"
    q = Query(project="cmip6")

    with (
        _RangeFixtureServer({f"/{fname}": payload}) as srv1,
        _RangeFixtureServer({f"/{fname}": payload}) as srv2,
    ):
        ds = _make_dataset(
            f"{srv1.base_url}/{fname}", payload, fname, alt=[f"{srv2.base_url}/{fname}"]
        )
        out1 = tmp_path / "multi_ok"
        rep1 = await download_plan(
            build_plan(
                q,
                SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
                out1,
                layout="flat",
            ),
            DownloadConfig(segmented=True, segment_min_bytes=1024, segment_count=4, max_retries=0),
        )
        assert rep1.downloaded == 1 and (out1 / fname).read_bytes() == payload
        assert verify_manifest(out1).ok == 1 and not list(out1.glob("*.part*"))
        assert any(r and r != "bytes=0-0" for _, r in srv1.requests)
        assert any(r and r != "bytes=0-0" for _, r in srv2.requests)

    # slow_range_paths passes bytes=0-0 probe, stalls during segment body -> switches mirror
    with (
        _RangeFixtureServer({f"/{fname}": payload}, slow_range_paths={f"/{fname}"}) as srv_slow,
        _RangeFixtureServer({f"/{fname}": payload}) as srv_fast,
    ):
        ds_fo = _make_dataset(
            f"{srv_slow.base_url}/{fname}", payload, fname, alt=[f"{srv_fast.base_url}/{fname}"]
        )
        out2 = tmp_path / "multi_fo"
        rep2 = await download_plan(
            build_plan(
                q,
                SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_fo]),
                out2,
                layout="flat",
            ),
            DownloadConfig(
                segmented=True,
                segment_min_bytes=1024,
                segment_count=4,
                min_speed_bps=500_000,
                stall_seconds=0.1,
                max_retries=0,
            ),
        )
        assert rep2.downloaded == 1 and (out2 / fname).read_bytes() == payload
        assert verify_manifest(out2).ok == 1
        assert len([r for _, r in srv_fast.requests if r and r != "bytes=0-0"]) == 4


async def test_segmented_resume_across_segment_count_change(tmp_path: Path) -> None:
    payload = b"S" * 64000
    fname = "tos_change_segs.nc"
    with _RangeFixtureServer({f"/{fname}": payload}) as srv:
        q = Query(project="cmip7")
        ds = _make_dataset(f"{srv.base_url}/{fname}", payload, fname)
        out = tmp_path / "segs"
        plan = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
            out,
            layout="flat",
        )
        dest = Path(plan.files[0].dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Old layout used 4 segments; only the first two survived a crash.
        dest.with_name(f"{fname}.part.0-15999.seg").write_bytes(payload[:16000])
        dest.with_name(f"{fname}.part.16000-31999.seg").write_bytes(payload[16000:20000])
        srv.requests.clear()
        rep = await download_plan(
            plan, DownloadConfig(segmented=True, segment_min_bytes=1024, segment_count=8)
        )
        assert rep.downloaded == 1 and dest.read_bytes() == payload
        range_reqs = [r for _, r in srv.requests if r and r != "bytes=0-0"]
        assert "bytes=20000-31999" in range_reqs
        assert not any(r.startswith("bytes=0-") for r in range_reqs)
        assert len(range_reqs) == 3
        assert not list(out.glob("*.part*"))

        # Invalid leftover layout (gap) must be discarded, not stitched.
        out_bad = tmp_path / "bad_segs"
        plan_bad = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
            out_bad,
            layout="flat",
        )
        dest_bad = Path(plan_bad.files[0].dest_path)
        dest_bad.parent.mkdir(parents=True, exist_ok=True)
        dest_bad.with_name(f"{fname}.part.0-15999.seg").write_bytes(payload[:16000])
        dest_bad.with_name(f"{fname}.part.32000-47999.seg").write_bytes(payload[32000:48000])
        rep_bad = await download_plan(
            plan_bad, DownloadConfig(segmented=True, segment_min_bytes=1024, segment_count=8)
        )
        assert rep_bad.downloaded == 1 and dest_bad.read_bytes() == payload


async def test_segmented_retry_resume_sends_if_range(tmp_path: Path) -> None:
    payload = b"R" * 64000
    fname = "tos_if_range.nc"
    etag = '"v1"'
    truncated = {"bytes=48000-63999"}
    seen: list[tuple[str | None, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            rng = self.headers.get("Range")
            seen.append((rng, self.headers.get("If-Range")))
            m = re.match(r"bytes=(\d+)-(\d*)$", rng or "")
            start = int(m.group(1)) if m else 0
            end = int(m.group(2)) if m and m.group(2) else len(payload) - 1
            chunk = payload[start : end + 1]
            if rng in truncated:
                truncated.remove(rng)
                chunk = chunk[:5000]
            self.send_response(206 if m else 200)
            self.send_header("ETag", etag)
            if m:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/{fname}"
        q = Query(project="cmip7")
        ds = _make_dataset(url, payload, fname)
        plan = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
            tmp_path / "ifrange",
            layout="flat",
        )
        rep = await download_plan(
            plan,
            DownloadConfig(
                segmented=True,
                segment_min_bytes=1024,
                segment_count=4,
                min_speed_bps=0,
                max_retries=2,
            ),
        )
        assert rep.downloaded == 1
        assert Path(plan.files[0].dest_path).read_bytes() == payload
        assert ("bytes=53000-63999", etag) in seen
        assert all(ir is None for rng, ir in seen if rng != "bytes=53000-63999")
    finally:
        httpd.shutdown()
        httpd.server_close()
