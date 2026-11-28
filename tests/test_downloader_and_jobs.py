from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cmipget.downloader import InsufficientDiskSpaceError, download_plan
from cmipget.exporter import export_plan
from cmipget.jobs import cancel_job, get_job, list_jobs, read_job_report, start_job
from cmipget.models import (
    DatasetRecord,
    DownloadConfig,
    DownloadPlan,
    FileAsset,
    PlannedFile,
    Query,
    SearchResult,
)
from cmipget.planner import build_plan, resolve_dest_path, verify_manifest


class _RangeFixtureServer:
    def __init__(
        self,
        files: dict[str, bytes],
        *,
        slow_paths: set[str] | None = None,
        ignore_range_paths: set[str] | None = None,
        corrupt_once_paths: set[str] | None = None,
    ) -> None:
        self.files = files
        self.slow_paths = slow_paths or set()
        self.ignore_range_paths = ignore_range_paths or set()
        self.corrupt_once_paths = set(corrupt_once_paths or set())
        self.requests: list[tuple[str, str | None]] = []
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                rng = self.headers.get("Range")
                server_ref.requests.append((self.path, rng))
                if self.path not in server_ref.files:
                    self.send_response(404)
                    self.end_headers()
                    return

                data = server_ref.files[self.path]
                total = len(data)
                if self.path in server_ref.slow_paths:
                    self.send_response(200)
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    try:
                        for i in range(0, total, 1024):
                            self.wfile.write(data[i : i + 1024])
                            self.wfile.flush()
                            time.sleep(0.05)
                    except OSError:
                        return
                    return

                if self.path in server_ref.corrupt_once_paths:
                    server_ref.corrupt_once_paths.remove(self.path)
                    data = b"X" * total

                if rng and self.path not in server_ref.ignore_range_paths:
                    m = re.match(r"bytes=(\d+)-(\d*)$", rng)
                    if not m:
                        self.send_response(416)
                        self.end_headers()
                        return
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else total - 1
                    if start >= total or end >= total or start > end:
                        self.send_response(416)
                        self.end_headers()
                        return
                    slice_bytes = data[start : end + 1]
                    # Deliberately omit Accept-Ranges just like live ESGF servers.
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(slice_bytes)))
                    self.end_headers()
                    self.wfile.write(slice_bytes)
                    return

                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _RangeFixtureServer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _make_dataset(
    url: str, data: bytes, filename: str, alt: list[str] | None = None
) -> DatasetRecord:
    sha = hashlib.sha256(data).hexdigest()
    return DatasetRecord(
        id="MIP-DRS7.CMIP7.CMIP.Test.M1.historical.r1i1p1f1.glb.mon.tas.tavg-h2m-hxy-u.gn.v20260101",
        project="cmip7",
        source_id="M1",
        experiment_id="historical",
        variable_id="tas",
        frequency="mon",
        variant_label="r1i1p1f1",
        files=[
            FileAsset(
                filename=filename,
                href=url,
                alternate_urls=alt or [],
                size_bytes=len(data),
                sha256=sha,
                local_path=f"MIP-DRS7/CMIP7/CMIP/Test/M1/historical/r1i1p1f1/glb/mon/tas/gn/{filename}",
                start_year=2000,
                end_year=2014,
            )
        ],
        globus_url="https://app.globus.org/file-manager?origin_id=test",
    )


def test_layout_guards_merge_urls_and_manifest_containment(tmp_path: Path) -> None:
    ds = _make_dataset("http://example/a.nc", b"abc", "tas_mon_200001-201412.nc")
    asset = ds.files[0]
    assert resolve_dest_path(tmp_path, "flat", ds, asset) == (
        tmp_path / "tas_mon_200001-201412.nc"
    ).resolve()
    assert "historical/tas/M1" in str(resolve_dest_path(tmp_path, "compact", ds, asset))
    assert "MIP-DRS7/CMIP7" in str(resolve_dest_path(tmp_path, "drs", ds, asset))

    for bad_path in ("../../etc/passwd", "subdir/bad\nname.nc"):
        bad_asset = asset.model_copy(update={"local_path": bad_path})
        with pytest.raises(ValueError):
            resolve_dest_path(tmp_path, "drs", ds, bad_asset)

    # Duplicate destination merges mirror URLs; verify_existing=False does not skip if size is None
    q = Query(project="cmip7")
    ds_m1 = _make_dataset("https://m1.example/a.nc", b"abc", "tas_mon_200001-201412.nc")
    ds_m2 = _make_dataset("https://m2.example/a.nc", b"abc", "tas_mon_200001-201412.nc")
    plan_merged = build_plan(
        q,
        SearchResult(query=q, total_matched=2, returned=2, datasets=[ds_m1, ds_m2]),
        tmp_path / "m",
        layout="flat",
    )
    assert len(plan_merged.files) == 1
    assert plan_merged.files[0].urls == ["https://m1.example/a.nc", "https://m2.example/a.nc"]

    nosize_ds = ds.model_copy(
        update={"files": [asset.model_copy(update={"size_bytes": None})]}
    )
    existing_dest = resolve_dest_path(tmp_path / "nosize", "flat", nosize_ds, nosize_ds.files[0])
    existing_dest.parent.mkdir(parents=True, exist_ok=True)
    existing_dest.write_bytes(b"stale")
    plan_nosize = build_plan(
        q,
        SearchResult(query=q, total_matched=1, returned=1, datasets=[nosize_ds]),
        tmp_path / "nosize",
        layout="flat",
        verify_existing=False,
    )
    assert plan_nosize.files[0].status == "download"

    # verify_manifest refuses paths escaping output directory
    bad_manifest = tmp_path / "bad_m" / "manifest.json"
    bad_manifest.parent.mkdir()
    bad_manifest.write_text(
        json.dumps({"version": 1, "files": {"/etc/passwd": {"filename": "passwd"}}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="escapes output directory"):
        verify_manifest(bad_manifest)


def test_export_rejects_newline_injection(tmp_path: Path) -> None:
    q = Query(project="cmip7")
    evil_plan = DownloadPlan(
        query=q,
        output_dir=str(tmp_path),
        layout="flat",
        total_files=1,
        files_to_download=1,
        files_skipped=0,
        total_bytes=10,
        bytes_to_download=10,
        free_disk_bytes=1000,
        disk_ok=True,
        exceeds_limit=False,
        files=[
            PlannedFile(
                dataset_id="ds1",
                project="cmip7",
                filename="a.nc",
                dest_path=str(tmp_path / "a.nc"),
                urls=["https://example.org/a.nc\n  dir=/tmp/evil"],
            )
        ],
    )
    with pytest.raises(ValueError, match="Unsafe URL"):
        export_plan(evil_plan, "aria2c")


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
        assert build_plan(q, SearchResult(query=q, total_matched=1, returned=1, datasets=[ds2]),
                          tmp_path / "lim", max_total_gb=0.00001).exceeds_limit is True
        with pytest.raises(InsufficientDiskSpaceError):
            await download_plan(tiny_plan.model_copy(update={"disk_ok": False}))


def test_background_jobs_complete_cancel_permissions_and_validation(tmp_path: Path) -> None:
    payload = b"0123456789ABCDEF" * 4096  # 64 KB
    fname = "tas_tavg-h2m-hxy-u_mon_glb_gn_M1_historical_r1i1p1f1_200001-201412.nc"
    with _RangeFixtureServer(
        {f"/fast/{fname}": payload, f"/slow/{fname}": payload},
        slow_paths={f"/slow/{fname}"},
    ) as srv:
        q = Query(project="cmip7")
        jobs_dir = tmp_path / "jobs"

        for bad_id in ("../evil", "/tmp/evil", "a/b"):
            with pytest.raises(ValueError, match="Invalid job_id"):
                get_job(bad_id, jobs_dir=jobs_dir)
            with pytest.raises(ValueError, match="Invalid job_id"):
                cancel_job(bad_id, jobs_dir=jobs_dir)
            with pytest.raises(ValueError, match="Invalid job_id"):
                read_job_report(bad_id, jobs_dir=jobs_dir)

        ds_fast = _make_dataset(f"{srv.base_url}/fast/{fname}", payload, fname)
        plan_fast = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_fast]),
            tmp_path / "out_fast",
        )
        job = start_job(plan_fast, DownloadConfig(), jobs_dir=jobs_dir)

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            cur = get_job(job.job_id, jobs_dir=jobs_dir)
            if cur.status in ("completed", "failed", "completed_with_errors"):
                break
            time.sleep(0.1)
        assert cur.status == "completed"
        assert cur.completed_files == 1
        rep = read_job_report(job.job_id, jobs_dir=jobs_dir)
        assert rep is not None and rep["downloaded"] == 1
        assert len(list_jobs(jobs_dir=jobs_dir)) == 1

        ds_slow = _make_dataset(f"{srv.base_url}/slow/{fname}", payload, fname)
        plan_slow = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_slow]),
            tmp_path / "out_slow",
        )
        # Proxy credentials must never persist in config.json (passed via env instead)
        cred_job = start_job(
            plan_slow,
            DownloadConfig(proxy="http://u:p@127.0.0.1:9"),
            jobs_dir=jobs_dir,
        )
        cfg_file = jobs_dir / cred_job.job_id / "config.json"
        assert stat.S_IMODE(os.stat(cfg_file).st_mode) == 0o600
        assert json.loads(cfg_file.read_text(encoding="utf-8"))["proxy"] is None
        cancel_job(cred_job.job_id, jobs_dir=jobs_dir)

        # Real slow download cancellation (without unreachable proxy) stops worker promptly
        slow_job = start_job(plan_slow, DownloadConfig(), jobs_dir=jobs_dir)
        run_deadline = time.monotonic() + 5.0
        while time.monotonic() < run_deadline:
            if get_job(slow_job.job_id, jobs_dir=jobs_dir).status == "running":
                break
            time.sleep(0.05)
        cancelled = cancel_job(slow_job.job_id, jobs_dir=jobs_dir)
        assert cancelled.status == "cancelled"
        time.sleep(0.4)
        assert get_job(slow_job.job_id, jobs_dir=jobs_dir).status == "cancelled"
        assert not Path(plan_slow.files[0].dest_path).exists()

        # Cancellation event during download_plan preserves finished files in manifest.json
        out_cancel = tmp_path / "out_cancel"
        f_ok = PlannedFile(
            dataset_id="ds1",
            project="cmip7",
            filename="ok.nc",
            dest_path=str(out_cancel / "ok.nc"),
            urls=[f"{srv.base_url}/fast/{fname}"],
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
        f_slow = PlannedFile(
            dataset_id="ds2",
            project="cmip7",
            filename="slow.nc",
            dest_path=str(out_cancel / "slow.nc"),
            urls=[f"{srv.base_url}/slow/{fname}"],
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
        p_cancel = DownloadPlan(
            query=q,
            output_dir=str(out_cancel),
            layout="flat",
            total_files=2,
            files_to_download=2,
            files_skipped=0,
            total_bytes=2 * len(payload),
            bytes_to_download=2 * len(payload),
            free_disk_bytes=10**9,
            disk_ok=True,
            exceeds_limit=False,
            files=[f_ok, f_slow],
        )
        ev = asyncio.Event()

        async def _run_cancel() -> None:
            def _on_prog(completed: int, *_args: object) -> None:
                if completed >= 1:
                    ev.set()

            with pytest.raises(RuntimeError, match="cancelled"):
                await download_plan(
                    p_cancel,
                    DownloadConfig(concurrency=2),
                    on_progress=_on_prog,
                    cancel_event=ev,
                )

        asyncio.run(_run_cancel())
        assert verify_manifest(out_cancel).ok == 1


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
