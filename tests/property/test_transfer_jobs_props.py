"""Bug-derived Hypothesis properties for RangeFile, segmented transfer, backoff, health & jobs."""

from __future__ import annotations

import asyncio
import json
import math
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from cmipget.jobs.journal import Journal
from cmipget.jobs.manager import _job_dir, _reconcile_unlocked, prune_jobs
from cmipget.models import DownloadConfig, DownloadPlan, JobRecord, PlannedFile, Query
from cmipget.transfer import bandwidth, http, scheduler
from cmipget.transfer.accounting import _ByteAccounting
from cmipget.transfer.bandwidth import _Budget
from cmipget.transfer.common import _cleanup_segments
from cmipget.transfer.errors import _Cooling, _failure, _is_non_retryable_http, _retry_delay
from cmipget.transfer.health import _PENALTY_TTL, _STATS_TTL, HostHealthTracker, _parse_stats
from cmipget.transfer.ranges import RangeFile
from cmipget.transfer.segmented import _ranges, _segment_layout
from tests.fixtures.plans import DATA, plan
from tests.property import FS_SETTINGS, PURE_SETTINGS

# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

_HEX64 = st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)
_SAFE_LABEL = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=10)
_HOST = st.builds(lambda a, b: f"{a}.{b}.org", _SAFE_LABEL, _SAFE_LABEL)


def _http_err(status: int, headers: dict[str, str] | None = None) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", "https://esgf.example.org/data/sample.nc")
    resp = httpx.Response(status, headers=headers or {}, request=req)
    return httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)


def _simple_plan(root: Path, files: list[PlannedFile]) -> DownloadPlan:
    return DownloadPlan(
        query=Query(project="cmip6"), output_dir=str(root), layout="flat",
        total_files=len(files), files_to_download=len(files), files_skipped=0,
        total_bytes=sum(f.size_bytes or 0 for f in files),
        bytes_to_download=sum(f.size_bytes or 0 for f in files),
        free_disk_bytes=10**12, disk_ok=True, exceeds_limit=False, files=files,
    )


# ---------------------------------------------------------------------------
# BUG-38 .. BUG-43: RangeFile & Segmented Partitioning / Recovery / Cleanup
# ---------------------------------------------------------------------------


@FS_SETTINGS
@given(
    bad_case=st.one_of(
        st.tuples(st.integers(min_value=-10, max_value=1), st.just(2), _HEX64),
        st.tuples(
            st.integers(min_value=2, max_value=1000),
            st.integers(min_value=-5, max_value=1),
            _HEX64,
        ),
        st.tuples(
            st.integers(min_value=2, max_value=100),
            st.integers(min_value=101, max_value=200),
            _HEX64,
        ),
        st.tuples(st.just(100_000), st.integers(min_value=65537, max_value=70000), _HEX64),
        st.tuples(
            st.just(1024),
            st.just(4),
            st.sampled_from(["", "abc", "0" * 63, "0" * 65, "A" * 64, "g" * 64]),
        ),
    )
)
def test_bug38_rangefile_rejects_invalid_geometry_and_bad_sha256(
    tmp_path: Path, bad_case: tuple[int, int, str]
) -> None:
    """BUG-38: RangeFile rejects invalid (size, count) geometries and bad SHA-256 cleanly."""
    size, count, digest = bad_case
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        dest = Path(td) / "file.nc"
        expected_exc = FileNotFoundError if count == 0 else ValueError
        with pytest.raises(expected_exc):
            RangeFile(dest, size, digest, count)
        assert not dest.with_name(dest.name + ".part.ranges").exists()
        assert not dest.with_name(dest.name + ".part.ranges.map").exists()


@FS_SETTINGS
@given(
    size=st.integers(min_value=8, max_value=4096),
    count=st.integers(min_value=2, max_value=8),
    sha=_HEX64,
    saved_val=st.integers(min_value=0, max_value=10_000),
    oob_idx=st.one_of(
        st.integers(min_value=-10, max_value=-1), st.integers(min_value=0, max_value=5)
    ),
)
def test_bug39_rangefile_save_offset_clamping_and_ce03_ce04_oob_bounds(
    tmp_path: Path, size: int, count: int, sha: str, saved_val: int, oob_idx: int
) -> None:
    """BUG-39 (CE-03/CE-04/INV-02/03): save/offset round-trips, clamps >len to 0, rejects OOB."""
    assume(count <= size)
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        dest = Path(td) / "data.nc"
        with RangeFile(dest, size, sha, count) as rf:
            seg_len = size // count
            rf.save(0, saved_val)
            got = rf.offset(0, seg_len)
            assert got == (saved_val if saved_val <= seg_len else 0)
            # Other slots remain untouched (0)
            assert rf.offset(1, seg_len) == 0

            # CE-03 (negative) and CE-04 (index >= count) must raise IndexError, preserving header
            bad_i = oob_idx if oob_idx < 0 else count + oob_idx
            header_before = rf.table.read_bytes()[: len(rf.header)]
            with pytest.raises(IndexError):
                rf.save(bad_i, 123)
            with pytest.raises(IndexError):
                rf.offset(bad_i, seg_len)
            assert rf.table.read_bytes()[: len(rf.header)] == header_before


@FS_SETTINGS
@given(
    size=st.integers(min_value=64, max_value=4096),
    old_count=st.integers(min_value=2, max_value=8),
    new_count=st.integers(min_value=2, max_value=8),
    sha=_HEX64,
)
def test_bug40_segment_count_change_preserves_ranges_with_zero_waste(
    tmp_path: Path, size: int, old_count: int, new_count: int, sha: str
) -> None:
    """BUG-40 (4->2 soak): Reopening RangeFile or _segment_layout preserves prior count & bytes."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        dest = Path(td) / "big.nc"
        old_ranges = _ranges(size, old_count)
        progress = [min(10, b - a + 1) for a, b in old_ranges]
        with RangeFile(dest, size, sha, old_count) as rf1:
            for i, v in enumerate(progress):
                rf1.save(i, v)

        # Re-opening with a different requested count (e.g., 4 -> 2) preserves old_count and offsets
        with RangeFile(dest, size, sha, new_count) as rf2:
            assert rf2.count == old_count
            for i, (a, b) in enumerate(old_ranges):
                assert rf2.offset(i, b - a + 1) == progress[i]

        # And file-based _segment_layout preserves saved segments across 4 -> 2 concurrency change
        saved = {old_ranges[0]}
        chosen = _segment_layout(dest, size, new_count, set(saved))
        assert saved.issubset(chosen)


@PURE_SETTINGS
@given(
    size=st.integers(min_value=2, max_value=10**9),
    count=st.integers(min_value=2, max_value=64),
)
def test_bug41_ranges_euclidean_partition_exactness(size: int, count: int) -> None:
    """BUG-41 (INV-01): _ranges(S, C) covers [0, S-1] with contiguous, disjoint, non-empty spans."""
    assume(count <= size)
    spans = _ranges(size, count)
    assert len(spans) == count
    assert spans[0][0] == 0
    assert spans[-1][1] == size - 1
    total = 0
    for i, (a, b) in enumerate(spans):
        assert a <= b
        total += b - a + 1
        if i > 0:
            assert a == spans[i - 1][1] + 1
    assert total == size


@FS_SETTINGS
@given(
    size=st.integers(min_value=32, max_value=1024),
    count=st.integers(min_value=2, max_value=6),
    sha=_HEX64,
    corrupt_kind=st.sampled_from(["bad_magic", "truncated_table", "wrong_digest", "wrong_size"]),
)
def test_bug42_corrupt_range_map_refused_preserving_part_ranges(
    tmp_path: Path, size: int, count: int, sha: str, corrupt_kind: str
) -> None:
    """BUG-42: Corrupt or mismatched .ranges.map raises ValueError while preserving .part.ranges."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        dest = Path(td) / "corrupt.nc"
        with RangeFile(dest, size, sha, count) as rf:
            rf.path.write_bytes(b"X" * size)
            table_path, part_path = rf.table, rf.path

        if corrupt_kind == "bad_magic":
            table_path.write_bytes(b"corrupt header\n" + b"\x00" * 32)
            req_size, req_sha = size, sha
        elif corrupt_kind == "truncated_table":
            raw = table_path.read_bytes()
            table_path.write_bytes(raw[:-1])
            req_size, req_sha = size, sha
        elif corrupt_kind == "wrong_digest":
            req_size = size
            req_sha = ("0" if sha[0] != "0" else "1") + sha[1:]
        else:
            req_size, req_sha = size + 1, sha

        with pytest.raises(ValueError):
            RangeFile(dest, req_size, req_sha, count)
        # .part.ranges must still exist untouched
        assert part_path.is_file()
        assert part_path.read_bytes() == b"X" * size


@FS_SETTINGS
@given(
    size=st.integers(min_value=32, max_value=512),
    count=st.integers(min_value=2, max_value=6),
    sha=_HEX64,
    orphan_only=st.booleans(),
)
def test_bug43_orphan_range_cleanup_preserves_unrelated_files(
    tmp_path: Path, size: int, count: int, sha: str, orphan_only: bool
) -> None:
    """BUG-43: RangeFile.cleanup removes matching pairs/orphans; _cleanup_segments keeps others."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        dest = Path(td) / "clean.nc"
        with RangeFile(dest, size, sha, count) as rf:
            part_path, table_path = rf.path, rf.table
        if orphan_only:
            part_path.unlink()

        unrelated = Path(td) / "clean.nc.part.notes.seg"
        unrelated.write_bytes(b"keep me")
        real_seg = Path(td) / "clean.nc.part.0-15.seg"
        real_seg.write_bytes(b"0" * 16)

        RangeFile.cleanup(dest, size, sha)
        assert not part_path.exists()
        assert not table_path.exists()

        _cleanup_segments(dest)
        assert not real_seg.exists()
        assert unrelated.is_file()


# ---------------------------------------------------------------------------
@PURE_SETTINGS
@given(field=st.sampled_from(["successes", "consecutive_failures", "consecutive_hard_failures"]))
def test_invalid_host_counter_does_not_discard_healthy_peer(field):
    now = time.time()
    hosts = {
        "good.example": {"updated_at": now, "successes": 1},
        "bad.example": {"updated_at": now, field: math.inf},
    }
    assert set(_parse_stats({"hosts": hosts}, now)) == {"good.example"}


@FS_SETTINGS
@given(size=st.integers(2, 65536), stage=st.sampled_from(["ranges", "map"]))
def test_bug62_failed_range_creation_is_retryable(tmp_path, size, stage):
    original_open = Path.open

    def fail_truncate(path, mode, **kwargs):
        stream = original_open(path, mode, **kwargs)
        if mode != "xb" or path.suffix != "." + stage:
            return stream
        wrapper = MagicMock(wraps=stream)
        wrapper.__enter__.return_value = wrapper
        wrapper.__exit__.side_effect = stream.__exit__
        wrapper.truncate.side_effect = OSError("disk full")
        return wrapper

    with tempfile.TemporaryDirectory(dir=tmp_path) as root:
        dest = Path(root) / "retry.nc"
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Path, "open", fail_truncate)
            with pytest.raises(OSError, match="disk full"):
                RangeFile(dest, size, "a" * 64, 2)
        assert not list(dest.parent.iterdir())
        with RangeFile(dest, size, "a" * 64, 2) as pair:
            assert pair.offset(0, size // 2) == 0


# BUG-44 .. BUG-47: Backoff, Retry-After, HTTP Classification & 429 Cooldown
# ---------------------------------------------------------------------------


@PURE_SETTINGS
@given(
    a1=st.integers(min_value=0, max_value=10),
    a2=st.integers(min_value=0, max_value=10),
    r1=st.floats(min_value=0.0, max_value=100_000.0, allow_nan=False, allow_infinity=False),
    r2=st.floats(min_value=0.0, max_value=100_000.0, allow_nan=False, allow_infinity=False),
)
def test_bug44_retry_delay_joint_monotonicity_and_bounds(
    a1: int, a2: int, r1: float, r2: float
) -> None:
    """BUG-44 (INV-14): _retry_delay(a, r) is monotonic in (a, r) in [max(60,r), max(21600,r)]."""
    lo_a, hi_a = sorted((a1, a2))
    lo_r, hi_r = sorted((r1, r2))
    d_lo = _retry_delay(lo_a, lo_r)
    d_hi = _retry_delay(hi_a, hi_r)
    assert d_lo <= d_hi
    assert d_lo >= max(60.0, lo_r)
    assert d_hi <= max(21600.0, hi_r)


@PURE_SETTINGS
@given(
    status=st.sampled_from([429, 503]),
    raw_sec=st.integers(min_value=-1000, max_value=200_000),
    mode=st.sampled_from(["int", "http_date", "garbage"]),
)
def test_bug45_failure_retry_after_parsing_and_clamping(
    status: int, raw_sec: int, mode: str
) -> None:
    """BUG-45: _failure parses integer/HTTP-date Retry-After and clamps strictly into [0, 86400]."""
    if mode == "int":
        hdr = str(raw_sec)
    elif mode == "http_date":
        dt = datetime.now(timezone.utc) + timedelta(seconds=raw_sec)
        hdr = format_datetime(dt, usegmt=True)
    else:
        hdr = "not-a-date-or-number"

    kind, delay = _failure(_http_err(status, {"Retry-After": hdr}))
    assert kind == f"HTTP_{status}"
    assert 0.0 <= delay <= 86400.0
    if mode == "int":
        if raw_sec < 0:
            assert delay == 0.0
        else:
            assert delay == min(86400.0, float(raw_sec))
    elif mode == "garbage":
        assert delay == 0.0


@PURE_SETTINGS
@given(
    status=st.integers(min_value=400, max_value=599),
    retry_after=st.one_of(st.none(), st.integers(min_value=1, max_value=300)),
)
def test_bug46_is_non_retryable_http_classification(
    status: int, retry_after: int | None
) -> None:
    """BUG-46: 408 without Retry-After is retryable; 404/429 and Retry-After>0 are non-retryable."""
    hdrs = {"Retry-After": str(retry_after)} if retry_after is not None else {}
    exc = _http_err(status, hdrs)
    non_retryable = _is_non_retryable_http(exc)

    if status == 408 and retry_after is None:
        assert non_retryable is False
    elif 400 <= status < 500 and status != 408:
        assert non_retryable is True
    elif retry_after is not None:
        assert non_retryable is True
    else:
        assert non_retryable is False

    assert _is_non_retryable_http(_Cooling("HTTP_429", 5.0)) is True


@PURE_SETTINGS
@given(
    retry_sec=st.integers(min_value=1, max_value=10),
)
def test_bug47_http_429_short_retry_after_enforces_budget_cooldown(retry_sec: int) -> None:
    """BUG-47 (U-04): HTTP 429 with short Retry-After arms _Budget cooldown and emits _Cooling."""
    async def _run() -> tuple[str, float]:
        budget = _Budget()
        with pytest.raises(httpx.HTTPStatusError):
            async with budget.slot():
                raise _http_err(429, {"Retry-After": str(retry_sec)})
        assert budget.reason == "HTTP_429"
        assert budget.until > time.monotonic()
        with pytest.raises(_Cooling) as exc_info:
            async with budget.slot():
                pass
        return _failure(exc_info.value)

    kind, rem = asyncio.run(_run())
    assert kind == "HTTP_429"
    assert 0.0 < rem <= retry_sec + 1.0


@FS_SETTINGS
@given(retry_sec=st.integers(1, 30), max_retries=st.integers(0, 4), failures=st.integers(1, 5))
def test_bug47_scheduler_respects_cooldown_and_retry_limit(
    tmp_path: Path, retry_sec: int, max_retries: int, failures: int,
) -> None:
    request_times = []
    started_at = time.time()
    elapsed = 0.0

    def monotonic():
        return elapsed

    def wall_time():
        return started_at + elapsed

    async def sleep(delay):
        nonlocal elapsed
        elapsed += delay

    def handler(_request):
        request_times.append(elapsed)
        if len(request_times) <= failures:
            return httpx.Response(429, headers={"Retry-After": str(retry_sec)})
        return httpx.Response(200, content=DATA)

    async def run(out_dir):
        cfg = DownloadConfig(max_retries=max_retries, solr_fallback=False)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await scheduler.download_plan(plan(out_dir), cfg, http_client=client)

    clock = SimpleNamespace(time=wall_time, monotonic=monotonic)
    with tempfile.TemporaryDirectory(dir=tmp_path) as td, pytest.MonkeyPatch.context() as patch:
        patch.setattr(scheduler, "time", clock)
        patch.setattr(http, "time", clock)
        patch.setattr(bandwidth, "_mono", monotonic)
        patch.setattr(asyncio, "sleep", sleep)
        report = asyncio.run(run(Path(td)))

    assert report.downloaded == int(failures <= max_retries)
    assert request_times == [i * retry_sec for i in range(min(failures, max_retries) + 1)]


# ---------------------------------------------------------------------------
# BUG-48 .. BUG-51: HostHealthTracker, EWMA, Penalty Decay & Normalization
# ---------------------------------------------------------------------------


@PURE_SETTINGS
@given(
    alpha=st.floats(min_value=0.01, max_value=1.0, allow_nan=False, allow_infinity=False),
    speeds=st.lists(
        st.integers(min_value=100, max_value=10_000_000), min_size=1, max_size=12
    ),
)
def test_bug48_ewma_convex_hull_and_ce16_alpha_domain(alpha: float, speeds: list[int]) -> None:
    """BUG-48 (INV-13/CE-16): Rejects invalid alpha; EWMA stays in [min(speeds), max(speeds)]."""
    for bad_alpha in (0.0, -0.5, 1.01, 2.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            HostHealthTracker(alpha=bad_alpha)

    tracker = HostHealthTracker(alpha=alpha)
    url = "https://fast.esgf.org/file.nc"
    for bps in speeds:
        tracker.record_success(url, bps, 1.0)
    ewma = tracker._stats["fast.esgf.org"].ewma_bps
    assert min(speeds) - 1e-6 <= ewma <= max(speeds) + 1e-6


@PURE_SETTINGS
@given(
    s_fast=st.integers(min_value=500_000, max_value=10_000_000),
    s_slow=st.integers(min_value=1_000, max_value=499_999),
)
def test_bug49_host_health_ranking_monotonicity_and_tiers(s_fast: int, s_slow: int) -> None:
    """BUG-49: rank_urls enforces healthy(fast>slow) > unseen > soft-penalized > hard-penalized."""
    tracker = HostHealthTracker()
    u_fast = "https://fast.esgf.org/f.nc"
    u_slow = "https://slow.esgf.org/f.nc"
    u_unseen = "https://unseen.esgf.org/f.nc"
    u_soft = "https://soft.esgf.org/f.nc"
    u_hard = "https://hard.esgf.org/f.nc"

    tracker.record_success(u_fast, s_fast, 1.0)
    tracker.record_success(u_slow, s_slow, 1.0)
    tracker.record_failure(u_soft, hard=False)
    tracker.record_failure(u_soft, hard=False)
    tracker.record_failure(u_hard, hard=True)

    ranked = tracker.rank_urls([u_hard, u_soft, u_unseen, u_slow, u_fast, u_fast])
    assert ranked == [u_fast, u_slow, u_unseen, u_soft, u_hard]


@PURE_SETTINGS
@given(
    bad_val=st.sampled_from([float("nan"), float("inf"), float("-inf"), -50.0, "garbage", None]),
    future_offset=st.integers(min_value=301, max_value=100_000),
    age_mode=st.sampled_from(["penalty_expired", "stats_expired"]),
)
def test_bug50_host_stats_ttl_decay_and_corrupt_json_resilience(
    bad_val: object, future_offset: int, age_mode: str
) -> None:
    """BUG-50: _parse_stats decays penalties >24h, drops >7d/future/NaN/Inf entries safely."""
    now = 1_750_000_000.0
    age = _PENALTY_TTL + 60.0 if age_mode == "penalty_expired" else _STATS_TTL + 60.0
    raw = {
        "hosts": {
            "bad.ewma.org": {"updated_at": now - 10, "ewma_bps": bad_val, "successes": 1},
            "future.org": {"updated_at": now + future_offset, "ewma_bps": 1000.0, "successes": 2},
            "aged.org": {
                "updated_at": now - age,
                "ewma_bps": 5000.0,
                "successes": 3,
                "consecutive_failures": 4,
                "consecutive_hard_failures": 2,
            },
        }
    }
    parsed = _parse_stats(raw, now)
    assert "future.org" not in parsed
    if isinstance(bad_val, float) and not math.isfinite(bad_val):
        assert "bad.ewma.org" not in parsed
    elif "bad.ewma.org" in parsed:
        assert math.isfinite(parsed["bad.ewma.org"].ewma_bps)
        assert parsed["bad.ewma.org"].ewma_bps >= 0.0

    if age_mode == "stats_expired":
        assert "aged.org" not in parsed
    else:
        assert "aged.org" in parsed
        assert parsed["aged.org"].consecutive_failures == 0
        assert parsed["aged.org"].consecutive_hard_failures == 0
        assert parsed["aged.org"].ewma_bps == 5000.0


@PURE_SETTINGS
@given(
    host=_HOST,
    scheme=st.sampled_from(["http", "https"]),
    custom_port=st.integers(min_value=8000, max_value=9000),
)
def test_bug51_host_normalization_case_dot_and_default_port(
    host: str, scheme: str, custom_port: int
) -> None:
    """BUG-51: HostHealthTracker._host normalizes case, trailing dot, and default 80/443 ports."""
    def_port = 443 if scheme == "https" else 80
    assert HostHealthTracker._host(f"{scheme}://{host}/a.nc") == host
    assert HostHealthTracker._host(f"{scheme}://{host.upper()}./a.nc") == host
    assert HostHealthTracker._host(f"{scheme}://{host}:{def_port}/a.nc") == host
    custom_url = f"{scheme}://{host}:{custom_port}/a.nc"
    assert HostHealthTracker._host(custom_url) == f"{host}:{custom_port}"
    assert HostHealthTracker._host("http://example.org:notaport/a.nc") == ""
    assert HostHealthTracker._host("http://[::1/a.nc") == ""


# ---------------------------------------------------------------------------
# BUG-52 .. BUG-55: Journal Monotonicity, Leases, prune_jobs & Job ID Safety
# ---------------------------------------------------------------------------


@FS_SETTINGS
@given(
    terminal_state=st.sampled_from(["VERIFIED", "COMPLETE"]),
    future_retry=st.integers(min_value=60, max_value=3600),
    sha=_HEX64,
)
def test_bug52_journal_monotonic_terminal_states_and_retry_preservation(
    tmp_path: Path, terminal_state: str, future_retry: int, sha: str
) -> None:
    """BUG-52: Reopening Journal keeps VERIFIED/COMPLETE and preserves future RETRY_WAIT."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        pf_done = PlannedFile(
            dataset_id="ds1", project="cmip6", filename="done.nc",
            dest_path=str(root / "done.nc"), urls=["https://esgf.example.org/done.nc"],
            size_bytes=128, sha256=sha,
        )
        pf_wait = PlannedFile(
            dataset_id="ds2", project="cmip6", filename="wait.nc",
            dest_path=str(root / "wait.nc"), urls=["https://esgf.example.org/wait.nc"],
            size_bytes=256, sha256=sha,
        )
        plan = _simple_plan(root, [pf_done, pf_wait])
        deadline = time.time() + future_retry

        j1 = Journal(root, plan)
        try:
            j1.mark(pf_done, terminal_state)
            j1.mark(pf_wait, "RETRY_WAIT", retry=deadline, error="HTTP_429")
        finally:
            j1.close()

        # Reopening on the same plan must NEVER regress terminal_state and keeps future retry
        j2 = Journal(root, plan)
        try:
            rows = dict(j2._conn.execute("SELECT dest, state FROM files").fetchall())
            assert rows[pf_done.dest_path] == terminal_state
            assert rows[pf_wait.dest_path] == "RETRY_WAIT"
        finally:
            j2.close()


@FS_SETTINGS
@given(fname=_SAFE_LABEL)
def test_bug53_journal_enforces_single_writer_lease(tmp_path: Path, fname: str) -> None:
    """BUG-53: Concurrent Journal on the same output_dir is refused; closing releases lease."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        pf = PlannedFile(
            dataset_id="ds1", project="cmip6", filename=f"{fname}.nc",
            dest_path=str(root / f"{fname}.nc"), urls=[f"https://esgf.example.org/{fname}.nc"],
            size_bytes=10,
        )
        plan = _simple_plan(root, [pf])
        j1 = Journal(root, plan)
        try:
            with pytest.raises(RuntimeError, match="Cannot lock transfer queue"):
                Journal(root, plan)
        finally:
            j1.close()

        # Once closed, a fresh Journal can acquire the lease cleanly
        j2 = Journal(root, plan)
        j2.close()


@FS_SETTINGS
@given(
    active_status=st.sampled_from(["queued", "running", "paused"]),
    terminal_status=st.sampled_from(["completed", "completed_with_errors", "failed", "cancelled"]),
    older_days=st.integers(min_value=1, max_value=30),
)
def test_bug54_prune_jobs_never_prunes_active_jobs_and_dry_run_is_readonly(
    tmp_path: Path, active_status: str, terminal_status: str, older_days: int
) -> None:
    """BUG-54 (U-01): prune_jobs keeps queued/running/paused jobs; dry_run mutates nothing."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        jroot = Path(td).resolve()
        old_dt = datetime.now(timezone.utc) - timedelta(days=older_days + 5)
        fresh_dt = datetime.now(timezone.utc)

        def _write_job(jid: str, status: str, dt: datetime, pid: int | None = None) -> Path:
            jdir = jroot / jid
            jdir.mkdir()
            rec = JobRecord(
                job_id=jid, status=status, created_at=dt.isoformat(), updated_at=dt.isoformat(),
                pid=pid, output_dir=str(jroot / f"out_{jid}"), total_files=1,
                plan_path=str(jdir / "plan.json"),
            )
            jf = jdir / "job.json"
            jf.write_text(rec.model_dump_json(), encoding="utf-8")
            os.utime(jf, (dt.timestamp(), dt.timestamp()))
            return jdir

        d_active = _write_job("job_active", active_status, old_dt, pid=999_999_999)
        d_old_term = _write_job("job_old_term", terminal_status, old_dt)
        d_fresh_term = _write_job("job_fresh_term", terminal_status, fresh_dt)
        active_record = (d_active / "job.json").read_bytes()
        transfer = jroot / ".transfers" / "old_queue"
        transfer.mkdir(parents=True)
        events = transfer / "events.jsonl"
        events.write_text("{}\n", encoding="utf-8")
        os.utime(events, (old_dt.timestamp(), old_dt.timestamp()))

        dry = prune_jobs(jroot, older_than_days=float(older_days), dry_run=True)
        assert dry["dry_run"] is True
        assert dry["removed_jobs"] == 1
        assert d_active.is_dir() and d_old_term.is_dir() and d_fresh_term.is_dir()
        assert (d_active / "job.json").read_bytes() == active_record
        assert not (d_active / ".job.lock").exists()

        live = prune_jobs(jroot, older_than_days=float(older_days), dry_run=False)
        assert live["removed_jobs"] == 1
        assert live["freed_bytes"] == dry["freed_bytes"]
        assert d_active.is_dir()
        assert (d_active / "job.json").read_bytes() == active_record
        assert d_fresh_term.is_dir()
        assert not d_old_term.exists()
        assert live["removed_transfers"] == 0
        assert events.read_text(encoding="utf-8") == "{}\n"


@FS_SETTINGS
@given(
    bad_id=st.sampled_from(["../escape", "a/b", "a\\b", "bad id", "", "a" * 65, "..", "."]),
    was_cancelled=st.booleans(),
)
def test_bug55_job_id_traversal_blocked_and_terminal_reconcile_clears_metadata(
    tmp_path: Path, bad_id: str, was_cancelled: bool
) -> None:
    """BUG-55 (INV-25): _job_dir rejects traversal IDs; dead-worker reconcile clears metadata."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        with pytest.raises(ValueError, match="Invalid job_id"):
            _job_dir(root, bad_id)

        jdir = root / "deadjob123"
        jdir.mkdir()
        if was_cancelled:
            (jdir / "cancel.flag").write_text("1", encoding="utf-8")
        now = datetime.now(timezone.utc).isoformat()
        rec = JobRecord(
            job_id="deadjob123", status="running", created_at=now, updated_at=now,
            pid=999_999_999, output_dir=str(root / "out"), total_files=2,
            current_file="tas.nc", waiting_for="retry", plan_path=str(jdir / "plan.json"),
        )
        jf = jdir / "job.json"
        jf.write_text(rec.model_dump_json(), encoding="utf-8")

        reconciled = _reconcile_unlocked(rec, jf)
        assert reconciled.status == ("cancelled" if was_cancelled else "failed")
        assert reconciled.waiting_for is None
        assert reconciled.current_file is None
        # Re-reconciling a terminal record is strictly absorbing (INV-25)
        reconciled2 = _reconcile_unlocked(reconciled, jf)
        assert reconciled2.status == reconciled.status
        assert json.loads(jf.read_text(encoding="utf-8"))["status"] == reconciled.status


@given(st.lists(st.tuples(st.integers(0, 2**32), st.integers(0, 2**32)), min_size=1, max_size=32))
def test_ce10_retained_and_discarded_segments_are_independent(segments):
    ledger = _ByteAccounting()
    for index, (saved, fresh) in enumerate(segments):
        ledger.observe(index, saved)
        ledger.receive(index, fresh)
        ledger.observe(index, saved + fresh)
        if index % 2:
            ledger.discard(index)
    ledger.move(list(range(len(segments))), "merged")
    assert ledger.reused == sum(saved for saved, _ in segments[::2])
    assert ledger.wasted == sum(fresh for _, fresh in segments[1::2])
    assert ledger.received == sum(fresh for _, fresh in segments)
    ledger.discard("merged")
    assert ledger.reused == 0
    assert ledger.wasted == ledger.received
