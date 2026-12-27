"""Regression tests for 0.1.5 48h soak findings S01–S06."""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest

from cmipget.jobs.worker import _run_worker
from cmipget.models import DownloadConfig, PlannedFile
from cmipget.planning.approval import freeze as save_plan
from cmipget.transfer import segmented as seg_mod
from cmipget.transfer.ranges import RangeFile
from cmipget.transfer.scheduler import download_plan
from cmipget.validation.diagnostics import doctor
from cmipget.validation.verify import verify_manifest
from tests.fixtures.plans import DATA, plan


async def test_s05_direct_range_fallback_promotes_contiguous_prefix_zero_waste(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S05: Falling back from direct RangeFile to single-stream reuses contiguous prefix."""
    monkeypatch.setattr(seg_mod, "_DIRECT_MIN", 1024)
    monkeypatch.setattr(seg_mod, "_BLOCK_SIZE", 4096)

    payload = (b"0123456789abcdef" * 512)[:8192]
    sha = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "tas.nc"
    p = plan(tmp_path, 1)
    p.files[0] = PlannedFile(
        project="cmip6",
        dataset_id="cmip6.s05",
        filename="tas.nc",
        dest_path=str(dest),
        size_bytes=len(payload),
        sha256=sha,
        urls=["https://node.example.org/tas.nc"],
    )
    p.total_bytes = len(payload)
    p.bytes_to_download = len(payload)

    # Pre-populate a RangeFile with segment 0 completely downloaded (half the file).
    ranges = seg_mod._ranges(len(payload), 2)
    half = ranges[0][1] - ranges[0][0] + 1
    with RangeFile(dest, len(payload), sha, 2) as rf:
        with rf.path.open("r+b") as fh:
            fh.seek(0)
            fh.write(payload[:half])
        rf.save(0, half)

    seen_ranges: list[str | None] = []
    attempt = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        rng = req.headers.get("Range")
        seen_ranges.append(rng)
        if attempt == 1:
            # Server rejects segmented Range with 200 -> triggers _RangeUnsupportedError
            return httpx.Response(200, content=b"not-206")
        assert rng == f"bytes={half}-", f"Expected single-stream resume from {half}, got {rng}"
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {half}-{len(payload) - 1}/{len(payload)}"},
            content=payload[half:],
        )

    cfg = DownloadConfig(
        segmented=True,
        segment_count=2,
        segment_min_bytes=1024,
        max_retries=0,
        solr_fallback=False,
        fallback_node_lookup=False,
        persist_host_stats=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rep = await download_plan(p, cfg, http_client=client)

    assert rep.downloaded == 1 and rep.failed == 0
    res = rep.results[0]
    assert res.reused_bytes == half
    assert res.wasted_bytes == 0
    assert res.bytes_downloaded == len(payload) - half
    assert dest.read_bytes() == payload
    # Neither .part nor .part.ranges/.map may remain on disk
    assert not list(tmp_path.glob("*.part*"))


async def test_s02_host_cooling_does_not_burn_queued_files_retry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S02: Queued files deferred by host _Cooling must not exhaust their recovery_rounds."""
    monkeypatch.setattr("cmipget.transfer.scheduler._retry_delay", lambda *_: 0.4)

    p = plan(tmp_path, 4)
    first_failed = False
    calls: dict[str, int] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal first_failed
        calls[req.url.path] = calls.get(req.url.path, 0) + 1
        if not first_failed:
            first_failed = True
            return httpx.Response(503, headers={"Retry-After": "1"})
        return httpx.Response(200, content=DATA)

    cfg = DownloadConfig(
        concurrency=4,
        max_retries=0,
        recovery_rounds=1,
        solr_fallback=False,
        fallback_node_lookup=False,
        persist_host_stats=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rep = await download_plan(p, cfg, http_client=client)

    assert rep.downloaded == 4 and rep.failed == 0
    assert rep.cooling_deferrals >= 1
    # Every file must have eventually succeeded once cooldown expired
    assert all((tmp_path / f"{i}.nc").read_bytes() == DATA for i in range(4))


async def test_s02_single_probe_recovery_after_host_cooldown() -> None:
    """S02: Cooldown resets host concurrency to 1 so only one probe runs after expiry."""
    from cmipget.transfer.bandwidth import _Budget

    budget = _Budget()
    assert budget.limit == 4
    with pytest.raises(httpx.HTTPStatusError):
        async with budget.slot():
            httpx.Response(
                503,
                headers={"Retry-After": "1"},
                request=httpx.Request("GET", "https://node.example.org/a.nc"),
            ).raise_for_status()
    assert budget.limit == 1
    assert budget.until > 0


async def test_s03_progress_completed_files_excludes_failures_and_matches_terminal(
    tmp_path: Path,
) -> None:
    """S03: Live completed_files must only count succeeded files, never failed items."""
    p = plan(tmp_path, 3)
    seen_done: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path in ("/0.nc", "/1.nc"):
            return httpx.Response(404)
        return httpx.Response(200, content=DATA)

    def on_prog(done: int, total: int, _b: int, _tb: int, _cur: str | None) -> None:
        seen_done.append(done)

    cfg = DownloadConfig(
        concurrency=1,
        max_retries=0,
        recovery_rounds=0,
        solr_fallback=False,
        fallback_node_lookup=False,
        persist_host_stats=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rep = await download_plan(p, cfg, http_client=client, on_progress=on_prog)

    assert rep.downloaded == 1 and rep.failed == 2
    assert max(seen_done) == 1, f"completed_files inflated by failures: {seen_done}"


async def test_s01_d06_doctor_separates_search_catalog_and_file_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S01/D06: Doctor separates search (200), THREDDS catalog (timeout), and file read (503)."""
    monkeypatch.setenv("CMIPGET_CACHE_DIR", str(tmp_path / "cache"))
    out = tmp_path / "out"
    out.mkdir()
    p = plan(out, 1)
    p.files[0].urls = [
        "https://esgf.nci.org.au/thredds/fileServer/CMIP7/CMIP/CSIRO/ACCESS-ESM1-6/tas.nc"
    ]
    key = save_plan(p)

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.endswith("/collections"):
            return httpx.Response(200, json={"collections": []})
        if "solr" in url:
            return httpx.Response(200, json={"response": {"docs": []}})
        if url.endswith("/catalog.xml"):
            raise httpx.ReadTimeout("catalog timeout")
        return httpx.Response(503)

    real_client = httpx.AsyncClient

    def mock_client(*_a, **_kw):
        return real_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr("cmipget.validation.diagnostics.httpx.AsyncClient", mock_client)
    res = await doctor(out, key=key, offline=False)

    assert res["status"] == "review"
    assert res["layers"]["search"]["ok"] == res["layers"]["search"]["total"]
    assert res["layers"]["catalog"]["ok"] == 0
    assert res["layers"]["catalog"]["hosts"][0]["error"] == "ReadTimeout"
    assert res["layers"]["file"]["ok"] == 0
    assert res["layers"]["file"]["hosts"][0]["http"] == 503
    # Last successful timestamp recorded for healthy search hosts, None for failing file host
    assert res["layers"]["search"]["hosts"][0]["last_ok_at"] is not None
    assert res["layers"]["file"]["hosts"][0]["last_ok_at"] is None


def test_s04_s06_missing_manifest_and_completed_with_errors_terminal(tmp_path: Path) -> None:
    """S04/S06: Missing manifest raises FileNotFoundError; partial success is terminal."""
    from cmipget.jobs import manager as jm

    with pytest.raises(FileNotFoundError):
        verify_manifest(tmp_path / "empty_dir")

    assert "completed_with_errors" in jm._TERMINAL_STATUSES
    assert "completed" in jm._TERMINAL_STATUSES
    assert "failed" in jm._TERMINAL_STATUSES
    assert "cancelled" in jm._TERMINAL_STATUSES
    assert "running" not in jm._TERMINAL_STATUSES
    assert _run_worker is not None
