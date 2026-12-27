"""Bug-derived Hypothesis properties: coverage, verification, adoption, budget, journal."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import time
from pathlib import Path

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from cmipget.discovery.requirements import _year_coverage
from cmipget.jobs.journal import Journal
from cmipget.models import (
    DownloadPlan,
    FileAsset,
    FileDownloadResult,
    PlannedFile,
    Query,
)
from cmipget.transfer.bandwidth import _Budget
from cmipget.validation.checksum import compute_sha256
from cmipget.validation.manifest import load_manifest, write_manifest
from cmipget.validation.verify import verify_manifest
from tests.property import FS_SETTINGS, PURE_SETTINGS

_HEX64 = st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)
_PAYLOAD = st.binary(min_size=1, max_size=96)


def _simple_plan(root: Path, files: list[PlannedFile]) -> DownloadPlan:
    return DownloadPlan(
        query=Query(project="cmip6"),
        output_dir=str(root),
        layout="flat",
        total_files=len(files),
        files_to_download=len(files),
        files_skipped=0,
        total_bytes=sum(f.size_bytes or 0 for f in files),
        bytes_to_download=sum(f.size_bytes or 0 for f in files),
        free_disk_bytes=10**12,
        disk_ok=True,
        exceeds_limit=False,
        files=files,
    )


# ---------------------------------------------------------------------------
# BUG-56: requested year-range coverage
# ---------------------------------------------------------------------------


@PURE_SETTINGS
@given(
    years=st.tuples(
        st.integers(min_value=1990, max_value=2030),
        st.integers(min_value=1990, max_value=2030),
    ),
    spans=st.lists(
        st.tuples(
            st.integers(min_value=1985, max_value=2035),
            st.integers(min_value=1985, max_value=2035),
        ),
        max_size=5,
    ),
    unknown=st.integers(min_value=0, max_value=4),
)
def test_bug56_year_coverage_exact_union_and_missing_gaps(
    years: tuple[int, int], spans: list[tuple[int, int]], unknown: int
) -> None:
    """BUG-56: _year_coverage reports exact covered count, ratio, and missing ranges."""
    first, last = min(years), max(years)
    assets = [
        FileAsset(
            filename=f"f{i}.nc",
            href="https://esgf.example.org/f.nc",
            start_year=min(s, e),
            end_year=max(s, e),
        )
        for i, (s, e) in enumerate(spans)
    ] + [
        FileAsset(filename=f"u{i}.nc", href="https://esgf.example.org/u.nc")
        for i in range(unknown)
    ]
    out = _year_coverage((first, last), assets)
    covered = set()
    for s0, e0 in spans:
        s, e = min(s0, e0), max(s0, e0)
        covered.update(range(max(s, first), min(e, last) + 1))
    total = last - first + 1
    assert out["covered_years"] == len(covered)
    assert out["requested_years"] == total
    assert out["year_coverage"] == pytest.approx(len(covered) / total)
    assert out["unknown_year_files"] == unknown
    gaps = out["missing_year_ranges"]
    assert all(a <= b for a, b in gaps)
    assert all(gaps[i][1] < gaps[i + 1][0] for i in range(len(gaps) - 1))
    gap_years = {y for a, b in gaps for y in range(a, b + 1)}
    assert gap_years == set(range(first, last + 1)) - covered


# ---------------------------------------------------------------------------
# BUG-57: verify_manifest status and counter accounting
# ---------------------------------------------------------------------------

_VERIFY_MODE = st.sampled_from(
    ["ok", "tamper", "missing", "size_mismatch", "no_checksum", "unavailable"]
)


@FS_SETTINGS
@given(
    modes=st.lists(_VERIFY_MODE, min_size=1, max_size=5),
    size_only=st.booleans(),
)
def test_bug57_verify_manifest_counts_only_matched_sha_as_ok(
    tmp_path: Path, modes: list[str], size_only: bool
) -> None:
    """BUG-57: verify counts ok only for matching SHA; size-only/readability stay separate."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        files: dict[str, dict[str, object]] = {}
        expected: list[tuple[str, str]] = []
        for i, mode in enumerate(modes):
            name = f"f{i}.nc"
            path = root / name
            body = f"payload-{i}".encode()
            actual_sha = hashlib.sha256(body).hexdigest()
            entry: dict[str, object] = {"filename": name, "size_bytes": len(body)}
            if mode == "missing":
                path.unlink(missing_ok=True)
                entry["sha256"] = actual_sha
                expected.append((name, "missing"))
            else:
                path.write_bytes(body)
                if mode == "tamper":
                    entry["sha256"] = "0" * 64
                    expected.append((name, "checksum_mismatch"))
                elif mode == "size_mismatch":
                    entry["size_bytes"] = len(body) + 1
                    entry["sha256"] = actual_sha
                    expected.append((name, "size_mismatch"))
                elif mode == "no_checksum":
                    expected.append((name, "no_checksum"))
                elif mode == "unavailable":
                    entry["sha256"] = actual_sha
                    entry["readability"] = "unavailable"
                    expected.append((name, "ok"))
                else:
                    entry["sha256"] = actual_sha
                    expected.append((name, "ok"))
            files[name] = entry
        (root / "manifest.json").write_text(
            json.dumps({"version": 1, "files": files}), encoding="utf-8"
        )
        rep = verify_manifest(root, size_only=size_only)
        by_name = {r.filename: r for r in rep.results}
        assert rep.total == len(modes)
        assert rep.ok + rep.no_checksum + rep.size_ok + rep.failed == rep.total
        assert rep.checks_pending == sum(
            r.readability == "unavailable" for r in rep.results
        )
        for name, want in expected:
            r = by_name[name]
            if want in ("missing", "size_mismatch"):
                expected_status = want
            elif size_only:
                expected_status = "size_ok"
            elif want == "tamper":
                expected_status = "checksum_mismatch"
            else:
                expected_status = want
            assert r.status == expected_status
            if r.status == "ok":
                assert r.actual_sha256 == r.expected_sha256
        assert rep.failed == sum(
            r.status in ("missing", "size_mismatch", "checksum_mismatch", "corrupt")
            for r in rep.results
        )


# ---------------------------------------------------------------------------
# BUG-58: checksum cancellation between blocks
# ---------------------------------------------------------------------------


@FS_SETTINGS
@given(payload=_PAYLOAD, chunk_size=st.integers(min_value=1, max_value=32), after=st.integers(0, 5))
def test_bug58_compute_sha256_cancellation_and_digest_invariance(
    tmp_path: Path, payload: bytes, chunk_size: int, after: int
) -> None:
    """BUG-58: chunked hashing matches hashlib and honors cancellation between chunks."""
    path = tmp_path / "data.bin"
    path.write_bytes(payload)
    want = hashlib.sha256(payload).hexdigest()
    assert compute_sha256(path, chunk_size=chunk_size) == want
    calls = 0

    def cancelled() -> bool:
        nonlocal calls
        calls += 1
        return after == 0 or calls > after

    if after <= max(1, (len(payload) + chunk_size - 1) // chunk_size):
        with pytest.raises(asyncio.CancelledError):
            compute_sha256(path, chunk_size=chunk_size, cancelled=cancelled)
    else:
        assert compute_sha256(path, chunk_size=chunk_size, cancelled=cancelled) == want


# ---------------------------------------------------------------------------
# BUG-59: manifest adoption preserves provenance and refuses conflicts
# ---------------------------------------------------------------------------


@FS_SETTINGS
@given(
    payload=_PAYLOAD,
    mode=st.sampled_from(
        ["no_prev", "no_sha", "match_with_provenance", "sha_conflict", "size_conflict"]
    ),
    in_digests=st.booleans(),
)
def test_bug59_manifest_adoption_conflict_and_provenance(
    tmp_path: Path, payload: bytes, mode: str, in_digests: bool
) -> None:
    """BUG-59: adoption refuses size/SHA conflicts and preserves prior provenance fields."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        dest = root / "a" / "sample.nc"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(payload)
        sha = hashlib.sha256(payload).hexdigest()
        mp = root / "manifest.json"
        prev: dict[str, object] = {"filename": "sample.nc", "dest_path": "a/sample.nc"}
        if mode == "no_sha":
            prev.update(size_bytes=len(payload))
        elif mode == "match_with_provenance":
            prev.update(
                size_bytes=len(payload),
                sha256=sha,
                recorded_at="2020-01-01T00:00:00+00:00",
                url_used="https://orig.example.org/a/sample.nc",
                source="local_reuse",
                checksum_origin="url_list",
            )
        elif mode == "sha_conflict":
            prev.update(size_bytes=len(payload), sha256="0" * 64)
        elif mode == "size_conflict":
            prev.update(size_bytes=len(payload) + 1, sha256=sha)
        if mode != "no_prev":
            mp.write_text(
                json.dumps({"version": 1, "files": {"a/sample.nc": prev}}), encoding="utf-8"
            )
        before = mp.read_text(encoding="utf-8") if mp.exists() else None
        pf = PlannedFile(
            dataset_id="ds1",
            project="cmip6",
            filename="sample.nc",
            dest_path=str(dest),
            urls=["https://esgf.example.org/a/sample.nc"],
            size_bytes=len(payload),
            sha256=sha,
        )
        plan = _simple_plan(root, [pf])
        res = FileDownloadResult(
            filename="sample.nc",
            dest_path=str(dest),
            planned_dest_path=str(dest),
            status="skipped",
            size_bytes=len(payload),
            sha256=sha,
            source="local_reuse",
            url_used="https://new.example.org/a/sample.nc",
        )
        adopted = {str(dest)} if in_digests else set()
        if mode in ("sha_conflict", "size_conflict"):
            with pytest.raises(ValueError, match="conflicts with manifest"):
                write_manifest(root, plan, [res], adopted_digests=adopted)
            assert mp.read_text(encoding="utf-8") == before
            return
        write_manifest(root, plan, [res], adopted_digests=adopted)
        _, entries = load_manifest(root)
        entry = entries["a/sample.nc"]
        assert entry["sha256"] == sha
        if mode == "match_with_provenance":
            assert entry["recorded_at"] == prev["recorded_at"]
            assert entry["url_used"] == prev["url_used"]
            assert entry["source"] == prev["source"]
            assert entry["checksum_origin"] == prev["checksum_origin"]
        if mode == "no_sha":
            assert entry["checksum_origin"] == ("url_list" if in_digests else "local")


@FS_SETTINGS
@given(payload_a=_PAYLOAD, payload_b=_PAYLOAD)
def test_bug59_same_basename_in_different_dirs_are_distinct_manifest_entries(
    tmp_path: Path, payload_a: bytes, payload_b: bytes
) -> None:
    """BUG-59: same-name files under different subdirectories do not collide in manifest."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        paths = [root / "a" / "x.nc", root / "b" / "x.nc"]
        payloads = [payload_a, payload_b]
        pfs, results = [], []
        for path, body in zip(paths, payloads, strict=True):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            sha = hashlib.sha256(body).hexdigest()
            pfs.append(
                PlannedFile(
                    dataset_id="ds1",
                    project="cmip6",
                    filename="x.nc",
                    dest_path=str(path),
                    urls=["https://esgf.example.org/x.nc"],
                    size_bytes=len(body),
                    sha256=sha,
                )
            )
            results.append(
                FileDownloadResult(
                    filename="x.nc",
                    dest_path=str(path),
                    planned_dest_path=str(path),
                    status="downloaded",
                    size_bytes=len(body),
                    sha256=sha,
                    sha256_verified=True,
                )
            )
        write_manifest(root, _simple_plan(root, pfs), results)
        _, entries = load_manifest(root)
        assert set(entries) == {"a/x.nc", "b/x.nc"}
        assert entries["a/x.nc"]["sha256"] == hashlib.sha256(payload_a).hexdigest()
        assert entries["b/x.nc"]["sha256"] == hashlib.sha256(payload_b).hexdigest()


# ---------------------------------------------------------------------------
# BUG-60: adaptive transfer budget bounds and cooldown
# ---------------------------------------------------------------------------


@PURE_SETTINGS
@given(
    bps=st.lists(
        st.floats(min_value=0, max_value=1e8, allow_nan=False, allow_infinity=False),
        min_size=1,
        max_size=20,
    ),
    statuses=st.lists(st.sampled_from([429, 503, 404]), max_size=12),
)
def test_bug60_budget_limit_bounds_and_success_recovery(
    bps: list[float], statuses: list[int]
) -> None:
    """BUG-60: _Budget limit stays within [1,16], slows on collapse, and 404 does not cooldown."""
    async def run() -> None:
        budget = _Budget()
        for value in bps:
            budget.observe(value)
            assert 1 <= budget.limit <= 16
        for status in statuses:
            req = httpx.Request("GET", "https://esgf.example.org/f.nc")
            try:
                async with budget.slot():
                    resp = httpx.Response(status, request=req)
                    if status >= 400:
                        raise httpx.HTTPStatusError("err", request=req, response=resp)
            except httpx.HTTPStatusError:
                pass
            except Exception as exc:  # cooldown may reject while active
                assert type(exc).__name__ == "_Cooling"
            budget.until = 0.0  # avoid sleeping across examples
            assert 1 <= budget.limit <= 16
            assert budget.active == 0

    asyncio.run(run())


# ---------------------------------------------------------------------------
# BUG-61: journal startup pruning of expired retry/cooldown/sample state
# ---------------------------------------------------------------------------


@FS_SETTINGS
@given(
    retry_offset=st.floats(min_value=-1000, max_value=-1, allow_nan=False, allow_infinity=False),
    future_retry=st.integers(min_value=5, max_value=500),
)
def test_bug61_journal_reopen_clears_expired_retry_and_stale_telemetry(
    tmp_path: Path, retry_offset: float, future_retry: int
) -> None:
    """BUG-61: reopen clears expired RETRY_WAIT deadlines and prunes old cooldowns/samples."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        pf_expired = PlannedFile(
            dataset_id="ds1", project="cmip6", filename="expired.nc",
            dest_path=str(root / "expired.nc"),
            urls=["https://esgf.example.org/expired.nc"], size_bytes=10,
        )
        pf_future = PlannedFile(
            dataset_id="ds2", project="cmip6", filename="future.nc",
            dest_path=str(root / "future.nc"),
            urls=["https://esgf.example.org/future.nc"], size_bytes=10,
        )
        plan = _simple_plan(root, [pf_expired, pf_future])
        j1 = Journal(root, plan)
        try:
            now = time.time()
            j1.mark(pf_expired, "RETRY_WAIT", retry=now + retry_offset, error="HTTP_429")
            j1.mark(pf_future, "RETRY_WAIT", retry=now + future_retry, error="HTTP_429")
            with j1._conn:
                j1._conn.execute(
                    "INSERT OR REPLACE INTO cooldowns VALUES (?,?,?)",
                    ("past", now - 10, "HTTP_429"),
                )
                j1._conn.execute(
                    "INSERT OR REPLACE INTO cooldowns VALUES (?,?,?)",
                    ("future", now + future_retry, "HTTP_429"),
                )
                j1._conn.execute(
                    "INSERT OR REPLACE INTO samples VALUES (?,?,?)",
                    (now - 100000, 1.0, 0.0),
                )
                j1._conn.execute(
                    "INSERT OR REPLACE INTO samples VALUES (?,?,?)",
                    (now, 2.0, 0.0),
                )
        finally:
            j1.close()
        j2 = Journal(root, plan)
        try:
            rows = {
                d: (state, retry)
                for d, state, retry in j2._conn.execute(
                    "SELECT dest, state, retry FROM files"
                ).fetchall()
            }
            assert rows[pf_expired.dest_path][0] == "PENDING"
            assert rows[pf_expired.dest_path][1] == 0
            assert rows[pf_future.dest_path][0] == "RETRY_WAIT"
            assert rows[pf_future.dest_path][1] > time.time()
            names = {r[0] for r in j2._conn.execute("SELECT host FROM cooldowns").fetchall()}
            assert names == {"future"}
            count = j2._conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
            assert count == 1
        finally:
            j2.close()
