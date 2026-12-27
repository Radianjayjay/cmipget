"""Bug-derived Hypothesis properties for parsing, semantics, planning, manifest, verify & report."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from cmipget.core.space import _DISK_BUFFER_BYTES, _transfer_limits
from cmipget.discovery.parsing import (
    _apply_years_filter,
    _merge_dataset_records,
    _parse_dt_year,
    parse_multihash_sha256,
)
from cmipget.discovery.semantics import (
    _variant_sort_key,
    collect_semantic_hints,
    file_overlaps_years,
    parse_filename_years,
    resolve_natural_terms,
    select_one_member,
)
from cmipget.jobs.journal import Journal
from cmipget.jobs.recovery import diagnose
from cmipget.models import (
    DatasetRecord,
    DownloadPlan,
    FileAsset,
    FileDownloadResult,
    PlannedFile,
    Query,
    SearchResult,
    __version__,
    parse_year_range,
)
from cmipget.output.report import render_report
from cmipget.planning.approval import transfer_blocker
from cmipget.planning.planner import build_plan, plan_totals
from cmipget.validation.manifest import _load_entries, load_manifest, write_manifest
from cmipget.validation.verify import verify_manifest
from tests.property import FS_SETTINGS, PURE_SETTINGS

# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

_HEX64 = st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)
_YEAR = st.integers(min_value=1, max_value=9999)
_SAFE_TOKEN = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=1, max_size=10)
_VARIANT_TUPLE = st.tuples(
    st.integers(min_value=1, max_value=200),
    st.integers(min_value=1, max_value=20),
    st.integers(min_value=1, max_value=20),
    st.integers(min_value=1, max_value=20),
)


def _fmt_variant(t: tuple[int, int, int, int]) -> str:
    return f"r{t[0]}i{t[1]}p{t[2]}f{t[3]}"


def _make_dataset(
    ds_id: str,
    *,
    source_id: str = "ACCESS-CM2",
    experiment_id: str = "historical",
    variable_id: str = "tas",
    variant_label: str = "r1i1p1f1",
    table_id: str = "Amon",
    grid_label: str = "gn",
    version: str = "v20200101",
    files: list[FileAsset] | None = None,
) -> DatasetRecord:
    return DatasetRecord(
        id=ds_id, project="cmip6", source_id=source_id, experiment_id=experiment_id,
        variable_id=variable_id, variant_label=variant_label, table_id=table_id,
        grid_label=grid_label, version=version, files=files or [],
    )


# ---------------------------------------------------------------------------
# BUG-19 .. BUG-26: Parsing, Years, Variants, Semantics, Merging & Dedup
# ---------------------------------------------------------------------------


@PURE_SETTINGS
@given(
    y1=st.integers(min_value=1000, max_value=2500),
    y2=st.integers(min_value=1000, max_value=2500),
    sep=st.sampled_from(["-", "–", ":"]),
)
def test_bug19_parse_year_range_valid_and_inverted_rejection(y1: int, y2: int, sep: str) -> None:
    """BUG-19: parse_year_range accepts YYYY / YYYY-YYYY and rejects inverted start > end."""
    assert parse_year_range(f"{y1:04d}") == (y1, y1)
    spec = f"{y1:04d}{sep}{y2:04d}"
    if y1 <= y2:
        assert parse_year_range(spec) == (y1, y2)
    else:
        with pytest.raises(ValueError):
            parse_year_range(spec)


@PURE_SETTINGS
@given(
    y1=st.integers(min_value=1000, max_value=2500),
    y2=st.integers(min_value=1000, max_value=2500),
    m1=st.sampled_from(["", "01", "0101", "01010000"]),
    m2=st.sampled_from(["", "12", "1231", "12312359"]),
    clim=st.booleans(),
    sha=_HEX64,
)
def test_bug20_filename_year_and_multihash_parsing(
    y1: int, y2: int, m1: str, m2: str, clim: bool, sha: str
) -> None:
    """BUG-20: parse_filename_years handles month/day/clim suffixes and rejects y1 > y2."""
    suffix = "-clim.nc" if clim else ".nc"
    fn = f"tas_Amon_ACCESS-CM2_historical_r1i1p1f1_gn_{y1:04d}{m1}-{y2:04d}{m2}{suffix}"
    parsed = parse_filename_years(fn)
    if y1 <= y2:
        assert parsed == (y1, y2)
    else:
        assert parsed is None

    # Also verify _parse_dt_year rejects BCE/negative dates and parses 4-digit ISO years
    assert _parse_dt_year(f"{y1:04d}-01-01T00:00:00Z") == y1
    assert _parse_dt_year(f"-{y1:04d}-01-01T00:00:00Z") is None
    # And multihash 1220-prefix or bare 64-hex normalizes to lowercase 64-hex
    assert parse_multihash_sha256(f"1220{sha.upper()}") == sha
    assert parse_multihash_sha256(sha.upper()) == sha


@PURE_SETTINGS
@given(
    f0=st.integers(min_value=1800, max_value=2100),
    f1=st.integers(min_value=1800, max_value=2100),
    q0=st.integers(min_value=1800, max_value=2100),
    q1=st.integers(min_value=1800, max_value=2100),
)
def test_bug21_closed_interval_year_overlap_and_ce24_malformed_guard(
    f0: int, f1: int, q0: int, q1: int
) -> None:
    """BUG-21 (CE-24/INV-22): Closed-interval overlap equivalence; malformed f0>f1 returns False."""
    res = file_overlaps_years((f0, f1), (q0, q1))
    if f0 > f1 or q0 > q1:
        assert res is False
    else:
        expected = max(f0, q0) <= min(f1, q1)
        assert res is expected
    assert file_overlaps_years(None, (q0, q1)) is True
    assert file_overlaps_years((f0, f1), None) is True


@PURE_SETTINGS
@given(
    spans=st.lists(
        st.tuples(
            st.integers(min_value=1850, max_value=2050),
            st.integers(min_value=0, max_value=50),
            st.one_of(st.none(), st.integers(min_value=1, max_value=10_000)),
        ),
        min_size=1,
        max_size=8,
    ),
    q0=st.integers(min_value=1850, max_value=2050),
    qlen=st.integers(min_value=0, max_value=60),
)
def test_bug22_apply_years_filter_recomputes_total_size(
    spans: list[tuple[int, int, int | None]], q0: int, qlen: int
) -> None:
    """BUG-22: _apply_years_filter drops non-overlapping files and recomputes total_size_bytes."""
    yr = (q0, q0 + qlen)
    files = [
        FileAsset(
            filename=f"tas_{i}_{s}-{s + d}.nc",
            href=f"https://esgf.example.org/tas_{i}.nc",
            size_bytes=sz, start_year=s, end_year=s + d,
        )
        for i, (s, d, sz) in enumerate(spans)
    ]
    ds = _make_dataset("ds1", files=files)
    filtered = _apply_years_filter([ds], yr)
    expected_kept = [f for f in files if file_overlaps_years((f.start_year, f.end_year), yr)]
    if not expected_kept:
        assert filtered == []
    else:
        assert len(filtered) == 1
        assert [f.filename for f in filtered[0].files] == [f.filename for f in expected_kept]
        if all(f.size_bytes is not None for f in expected_kept):
            assert filtered[0].total_size_bytes == sum(f.size_bytes or 0 for f in expected_kept)
        else:
            assert filtered[0].total_size_bytes is None


@PURE_SETTINGS
@given(a=_VARIANT_TUPLE, b=_VARIANT_TUPLE, c=_VARIANT_TUPLE)
def test_bug23_variant_sort_key_numeric_total_order(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
    c: tuple[int, int, int, int],
) -> None:
    """BUG-23: _variant_sort_key orders r<N>i<N>p<N>f<N> numerically (r2 < r10), r1i1p1f1 first."""
    va, vb, vc = _fmt_variant(a), _fmt_variant(b), _fmt_variant(c)
    ka, kb, kc = _variant_sort_key(va), _variant_sort_key(vb), _variant_sort_key(vc)

    # r1i1p1f1 is strictly minimal among all distinct variants
    k1 = _variant_sort_key("r1i1p1f1")
    if va != "r1i1p1f1":
        assert k1 < ka
    # Numeric tuple ordering matches key ordering for non-r1i1p1f1 variants
    if va != "r1i1p1f1" and vb != "r1i1p1f1":
        assert (ka < kb) == (a < b)
    # Transitivity
    if ka < kb and kb < kc:
        assert ka < kc
    # Concrete historical regression: r2i1p1f1 < r10i1p1f1
    assert _variant_sort_key("r2i1p1f1") < _variant_sort_key("r10i1p1f1")
    # Valid realization always beats non-standard/None label
    assert ka < _variant_sort_key("custom_member")
    assert ka < _variant_sort_key(None)


@PURE_SETTINGS
@given(
    term=st.one_of(
        st.sampled_from(["气温", "降水", "海表温度", "sst", "historical", "ssp245", "月均"]),
        st.text(min_size=1, max_size=24),
    ),
    project=st.sampled_from(["cmip7", "cmip6"]),
)
def test_bug24_semantic_nl_resolution_and_cross_gen_hints(term: str, project: str) -> None:
    """BUG-24: NL term resolution and cross-generation hints are total and map CMIP6<->CMIP7."""
    res = resolve_natural_terms([term], project=project)
    if term.strip():
        assert len(res) == 1
        assert res[0].source in ("glossary", "vocabulary", "unmatched")
    else:
        assert res == []

    # Cross-generation CMIP6 ssp245 + Amon on CMIP7 always emits actionable hints
    hints = collect_semantic_hints(
        Query(project="cmip7", experiment_id=["ssp245"], table_id=["Amon"]), "cmip7"
    )
    fields = {h.field for h in hints}
    assert {"experiment_id", "table_id"} <= fields


@PURE_SETTINGS
@given(
    sha_a=_HEX64,
    sha_b=_HEX64,
    size_a=st.integers(min_value=10, max_value=10_000),
    size_b=st.integers(min_value=10, max_value=10_000),
)
def test_bug25_merge_dataset_records_dedup_and_conflict_guard(
    sha_a: str, sha_b: str, size_a: int, size_b: int
) -> None:
    """BUG-25: _merge_dataset_records merges replicas idempotently and blocks SHA/size clashes."""
    f1 = FileAsset(
        filename="tas.nc", href="https://node1.example.org/tas.nc",
        sha256=sha_a, size_bytes=size_a,
    )
    f2 = FileAsset(
        filename="tas.nc", href="https://node2.example.org/tas.nc",
        sha256=sha_b, size_bytes=size_b,
    )
    stac_ds = _make_dataset("CMIP6.d1", files=[f1])
    solr_ds = _make_dataset("CMIP6.d1", files=[f2])

    merged, added_ds, merged_rep = _merge_dataset_records([stac_ds], [solr_ds])
    assert len(merged) == 1
    assert added_ds == 0
    if sha_a == sha_b and size_a == size_b:
        assert merged_rep == 1
        assert "https://node2.example.org/tas.nc" in merged[0].files[0].alternate_urls
        # Merging the same replica again is idempotent (0 new replicas)
        _, _, rep2 = _merge_dataset_records(merged, [solr_ds])
        assert rep2 == 0
    else:
        assert merged_rep == 0
        assert "https://node2.example.org/tas.nc" not in merged[0].files[0].alternate_urls


@PURE_SETTINGS
@given(
    variants=st.lists(_VARIANT_TUPLE, min_size=1, max_size=10),
    by_model_group=st.booleans(),
)
def test_bug26_select_one_member_minimal_and_idempotent(
    variants: list[tuple[int, int, int, int]], by_model_group: bool
) -> None:
    """BUG-26: select_one_member chooses minimal _variant_sort_key and is idempotent."""
    vlabels = [_fmt_variant(v) for v in variants]
    datasets = [
        _make_dataset(f"ds_{i}", variant_label=vl) for i, vl in enumerate(vlabels)
    ]
    picked = select_one_member(datasets, by_model_group=by_model_group)
    assert 1 <= len(picked) <= len(datasets)
    min_key = min(_variant_sort_key(v) for v in vlabels)
    assert all(_variant_sort_key(d.variant_label) == min_key for d in picked)
    # Idempotence: f(f(x)) == f(x)
    assert [d.id for d in select_one_member(picked, by_model_group=by_model_group)] == [
        d.id for d in picked
    ]


# ---------------------------------------------------------------------------
# BUG-27 .. BUG-32: Planning, Byte Conservation, Size Known, Disk & Blockers
# ---------------------------------------------------------------------------


@PURE_SETTINGS
@given(
    items=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=10**9),
            st.sampled_from(["download", "skip_verified", "skip_local"]),
        ),
        min_size=0,
        max_size=12,
    ),
    free=st.integers(min_value=0, max_value=10**12),
)
def test_bug27_plan_totals_byte_and_file_conservation(
    items: list[tuple[int, str]], free: int
) -> None:
    """BUG-27: plan_totals conserves total_files and total_bytes == download + skipped."""
    pfs = [
        PlannedFile(
            dataset_id=f"ds{i}", project="cmip6", filename=f"f{i}.nc",
            dest_path=f"/tmp/out/f{i}.nc", urls=[f"https://esgf.example.org/f{i}.nc"],
            size_bytes=sz, status=st_val,
        )
        for i, (sz, st_val) in enumerate(items)
    ]
    tot = plan_totals(pfs, free, None, [])
    skipped_bytes = sum(sz for sz, s in items if s != "download")
    assert tot["total_files"] == tot["files_to_download"] + tot["files_skipped"]
    assert tot["total_bytes"] == tot["bytes_to_download"] + skipped_bytes
    assert tot["bytes_to_download"] == sum(sz for sz, s in items if s == "download")


@PURE_SETTINGS
@given(
    known_sizes=st.lists(st.integers(min_value=0, max_value=10**6), min_size=0, max_size=6),
    unknown_count=st.integers(min_value=1, max_value=4),
    max_gb=st.floats(min_value=0.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
)
def test_bug28_unknown_size_monotonicity_forces_confirmation(
    known_sizes: list[int], unknown_count: int, max_gb: float
) -> None:
    """BUG-28: If ANY pending file has size_bytes=None, size_known=False and exceeds_limit=True."""
    pfs = [
        PlannedFile(
            dataset_id=f"k{i}", project="cmip6", filename=f"k{i}.nc",
            dest_path=f"/tmp/out/k{i}.nc", urls=[f"https://esgf.example.org/k{i}.nc"],
            size_bytes=sz, status="download",
        )
        for i, sz in enumerate(known_sizes)
    ] + [
        PlannedFile(
            dataset_id=f"u{i}", project="cmip6", filename=f"u{i}.nc",
            dest_path=f"/tmp/out/u{i}.nc", urls=[f"https://esgf.example.org/u{i}.nc"],
            size_bytes=None, status="download",
        )
        for i in range(unknown_count)
    ]
    tot = plan_totals(pfs, 10**13, max_gb, [])
    assert not all(f.size_bytes is not None for f in pfs)
    assert tot["exceeds_limit"] is True
    assert any("unknown size_bytes" in n for n in tot["notices"])


@PURE_SETTINGS
@given(
    size=st.integers(min_value=0, max_value=20 * 1024**3),
    max_gb=st.floats(min_value=0.0, max_value=20.0, allow_nan=False, allow_infinity=False),
)
def test_bug29_exceeds_limit_exact_boundary_and_invalid_max_gb(size: int, max_gb: float) -> None:
    """BUG-29: _transfer_limits enforces exact size > max_gb * 1024^3 and rejects NaN/Inf/<0."""
    _, exceeds = _transfer_limits(10**14, size, max_gb, unknown=False, pending_files=1)
    assert exceeds is (size > max_gb * 1024**3)
    for bad in (-1.0, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            _transfer_limits(10**14, size, bad)


@PURE_SETTINGS
@given(
    free=st.integers(min_value=0, max_value=3 * _DISK_BUFFER_BYTES),
    size=st.integers(min_value=0, max_value=_DISK_BUFFER_BYTES),
    pending=st.integers(min_value=0, max_value=5),
)
def test_bug30_disk_ok_margin_and_ce24_zero_byte_equivalence(
    free: int, size: int, pending: int
) -> None:
    """BUG-30 (CE-24/INV-23): disk_ok enforces free > size + 100 MiB whenever pending > 0."""
    disk_ok, _ = _transfer_limits(free, size, None, unknown=False, pending_files=pending)
    if pending > 0 or size > 0:
        assert disk_ok is (free > size + _DISK_BUFFER_BYTES)
    else:
        assert disk_ok is True


@PURE_SETTINGS
@given(
    files_to_download=st.integers(min_value=0, max_value=5),
    disk_ok=st.booleans(),
    exceeds_limit=st.booleans(),
)
def test_bug31_transfer_blocker_priority_disk_over_confirmation(
    files_to_download: int, disk_ok: bool, exceeds_limit: bool
) -> None:
    """BUG-31: transfer_blocker prioritizes insufficient_disk_space over confirmation_required."""
    plan = DownloadPlan(
        query=Query(project="cmip6"), output_dir="/tmp/out", layout="flat",
        total_files=files_to_download, files_to_download=files_to_download, files_skipped=0,
        total_bytes=0, bytes_to_download=0, free_disk_bytes=0,
        disk_ok=disk_ok, exceeds_limit=exceeds_limit, files=[],
    )
    blocker = transfer_blocker(plan)
    if files_to_download > 0 and not disk_ok:
        assert blocker == "insufficient_disk_space"
    elif exceeds_limit:
        assert blocker == "confirmation_required"
    else:
        assert blocker is None


@FS_SETTINGS
@given(
    sha1=_HEX64,
    sha2=_HEX64,
    extra_count=st.integers(min_value=1, max_value=5),
)
def test_bug32_build_plan_unique_dest_paths_and_conflict_notice(
    tmp_path: Path, sha1: str, sha2: str, extra_count: int
) -> None:
    """BUG-32: build_plan produces unique dest_paths and warns on conflicting duplicate targets."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        f_a = FileAsset(
            filename="tas_dup.nc", href="https://n1.example.org/tas_dup.nc",
            size_bytes=100, sha256=sha1,
        )
        f_b = FileAsset(
            filename="tas_dup.nc", href="https://n2.example.org/tas_dup.nc",
            size_bytes=100, sha256=sha2,
        )
        others = [
            FileAsset(
                filename=f"tas_{i}.nc", href=f"https://n1.example.org/tas_{i}.nc", size_bytes=50
            )
            for i in range(extra_count)
        ]
        ds1 = _make_dataset("ds_same", files=[f_a, *others])
        ds2 = _make_dataset("ds_same", files=[f_b])
        q = Query(project="cmip6")
        sr = SearchResult(query=q, total_matched=2, returned=2, datasets=[ds1, ds2])
        plan = build_plan(q, sr, td, layout="compact", verify_existing=False)

        dests = [f.dest_path for f in plan.files]
        assert len(dests) == len(set(dests))
        dup_pf = next(f for f in plan.files if f.filename == "tas_dup.nc")
        if sha1 == sha2:
            assert "https://n2.example.org/tas_dup.nc" in dup_pf.urls
        else:
            assert dup_pf.sha256 == sha1
            assert any("Skipped conflicting duplicate target" in n for n in plan.notices)


# ---------------------------------------------------------------------------
# BUG-33 .. BUG-37: Manifest, Verification, Tamper Detection, Report & ETA
# ---------------------------------------------------------------------------


@FS_SETTINGS
@given(
    payload=st.binary(min_size=1, max_size=4096),
    flip_idx=st.integers(min_value=0, max_value=4095),
    flip_mask=st.integers(min_value=1, max_value=255),
)
def test_bug33_verify_manifest_detects_any_single_byte_tamper(
    tmp_path: Path, payload: bytes, flip_idx: int, flip_mask: int
) -> None:
    """BUG-33: Any 1-byte tamper at any offset in a manifest-tracked file MUST fail verification."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        fpath = root / "sample.nc"
        fpath.write_bytes(payload)
        sha = hashlib.sha256(payload).hexdigest()

        pf = PlannedFile(
            dataset_id="ds1", project="cmip6", filename="sample.nc", dest_path=str(fpath),
            urls=["https://esgf.example.org/sample.nc"], size_bytes=len(payload), sha256=sha,
        )
        plan = DownloadPlan(
            query=Query(project="cmip6"), output_dir=str(root), layout="flat",
            total_files=1, files_to_download=1, files_skipped=0,
            total_bytes=len(payload), bytes_to_download=len(payload),
            free_disk_bytes=10**12, disk_ok=True, exceeds_limit=False, files=[pf],
        )
        res = FileDownloadResult(
            filename="sample.nc", dest_path=str(fpath), status="downloaded",
            bytes_downloaded=len(payload), size_bytes=len(payload),
            sha256=sha, sha256_verified=True,
        )
        write_manifest(root, plan, [res])

        ok_rep = verify_manifest(root)
        assert ok_rep.ok == 1 and ok_rep.failed == 0

        # Flip 1 byte at offset (flip_idx % len(payload))
        pos = flip_idx % len(payload)
        tampered = bytearray(payload)
        tampered[pos] ^= flip_mask
        fpath.write_bytes(bytes(tampered))

        bad_rep = verify_manifest(root)
        assert bad_rep.ok == 0
        assert bad_rep.failed == 1
        assert bad_rep.results[0].status == "checksum_mismatch"


@FS_SETTINGS
@given(
    escape_rel=st.sampled_from(["../escape.nc", "../../etc/passwd", "/etc/passwd"]),
)
def test_bug34_verify_manifest_rejects_path_escape_and_reports_size_or_missing(
    tmp_path: Path, escape_rel: str
) -> None:
    """BUG-34: verify_manifest blocks manifest path escapes and detects missing/size_mismatch."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        mp = root / "manifest.json"
        mp.write_text(json.dumps({
            "version": 1,
            "files": {escape_rel: {"filename": "x.nc", "size_bytes": 1, "sha256": "0" * 64}},
        }), encoding="utf-8")
        with pytest.raises(ValueError, match="escapes output directory"):
            verify_manifest(root)

        # Missing and size mismatch detection
        f_sz = root / "wrong_size.nc"
        f_sz.write_bytes(b"abc")
        mp.write_text(json.dumps({
            "version": 1,
            "files": {
                "missing.nc": {"filename": "missing.nc", "size_bytes": 5, "sha256": "0" * 64},
                "wrong_size.nc": {
                    "filename": "wrong_size.nc", "size_bytes": 10, "sha256": "0" * 64
                },
            },
        }), encoding="utf-8")
        rep = verify_manifest(root)
        statuses = {r.filename: r.status for r in rep.results}
        assert statuses == {"missing.nc": "missing", "wrong_size.nc": "size_mismatch"}
        assert rep.failed == 2 and rep.ok == 0


@FS_SETTINGS
@given(
    sha_a=_HEX64,
    sha_b=_HEX64,
    sz_a=st.integers(min_value=1, max_value=10_000),
    sz_b=st.integers(min_value=1, max_value=10_000),
)
def test_bug35_manifest_roundtrip_and_stat_cache_invalidation(
    tmp_path: Path, sha_a: str, sha_b: str, sz_a: int, sz_b: int
) -> None:
    """BUG-35: Manifest round-trip uses relative POSIX keys and invalidates cache on size/mtime."""
    assume(sha_a != sha_b)
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        mp = root / "manifest.json"
        doc1 = {
            "version": 1,
            "files": {"sub/a.nc": {"filename": "a.nc", "sha256": sha_a, "size_bytes": sz_a}},
        }
        mp.write_text(json.dumps(doc1), encoding="utf-8")

        e1 = _load_entries(mp)
        assert e1["sub/a.nc"]["sha256"] == sha_a

        # Overwrite in place and bump mtime_ns to prove stat cache invalidates
        st_before = mp.stat()
        doc2 = {
            "version": 1,
            "files": {"sub/a.nc": {"filename": "a.nc", "sha256": sha_b, "size_bytes": sz_b}},
        }
        mp.write_text(json.dumps(doc2), encoding="utf-8")
        os.utime(mp, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 5_000_000))

        e2 = _load_entries(mp)
        assert e2["sub/a.nc"]["sha256"] == sha_b
        _, loaded = load_manifest(root)
        assert loaded["sub/a.nc"]["sha256"] == sha_b


@PURE_SETTINGS
@given(
    xss=st.sampled_from([
        "<script>alert(1)</script>",
        '"><img src=x onerror=alert(1)>',
        "<svg/onload=prompt(1)>",
        "a & b < c > d 'e' \"f\"",
    ]),
    ds_ver=st.from_regex(r"v20[0-2][0-9](0[1-9]|1[0-2])(0[1-9]|1[0-9]|2[0-8])", fullmatch=True),
    formula=st.sampled_from(["=1+1", "+cmd", "-2+3", "@SUM(A1)"]),
)
def test_bug36_render_report_html_xss_escaping_and_version_policy(
    xss: str, ds_ver: str, formula: str
) -> None:
    """BUG-36: render_report escapes HTML XSS, omits pkg version in HTML, keeps dataset version."""
    data = {
        "summary": {
            "version": __version__,
            "status": "ok",
            "dataset_references": [f"CMIP6.test.{ds_ver} · {xss}"],
        },
        "records": [{
            "file": xss,
            "dataset": formula,
            "version": ds_ver,
            "check": "ok",
        }],
    }
    html_out = render_report(data, "html")
    assert "<script>" not in html_out
    assert "<img " not in html_out
    assert "<svg" not in html_out
    # HTML omits package version row while keeping dataset version vYYYYMMDD
    assert ds_ver in html_out
    assert f"<td>version</td><td>{__version__}</td>" not in html_out

    # JSON preserves package version
    parsed_json = json.loads(render_report(data, "json"))
    assert parsed_json["summary"]["version"] == __version__

    # CSV neutralizes formula-leading cells with leading single quote
    csv_out = render_report(data, "csv")
    assert f"'{formula}" in csv_out


@FS_SETTINGS
@given(
    has_unknown_active=st.booleans(),
    active_count=st.integers(min_value=0, max_value=4),
    known_size=st.integers(min_value=1, max_value=10**7),
    completed_sample=st.integers(min_value=0, max_value=10**6),
)
def test_bug37_diagnose_eta_domain_safety_and_ce26_unknown_size(
    tmp_path: Path,
    has_unknown_active: bool,
    active_count: int,
    known_size: int,
    completed_sample: int,
) -> None:
    """BUG-37 (CE-26/INV-28): diagnose ETA is None if unknown/inactive/zero speed, else >= 1."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        pfs: list[PlannedFile] = []
        for i in range(active_count):
            sz = None if (has_unknown_active and i == 0) else known_size
            pfs.append(
                PlannedFile(
                    dataset_id=f"ds{i}", project="cmip6", filename=f"f{i}.nc",
                    dest_path=str(root / f"f{i}.nc"), urls=[f"https://esgf.example.org/f{i}.nc"],
                    size_bytes=sz, status="download",
                )
            )
        if not pfs:
            pfs.append(
                PlannedFile(
                    dataset_id="done0", project="cmip6", filename="done0.nc",
                    dest_path=str(root / "done0.nc"), urls=["https://esgf.example.org/done0.nc"],
                    size_bytes=known_size, status="skip_verified",
                )
            )
        plan = DownloadPlan(
            query=Query(project="cmip6"), output_dir=str(root), layout="flat",
            total_files=len(pfs), files_to_download=active_count,
            files_skipped=len(pfs) - active_count,
            total_bytes=sum(f.size_bytes or 0 for f in pfs),
            bytes_to_download=sum(f.size_bytes or 0 for f in pfs if f.status == "download"),
            free_disk_bytes=10**12, disk_ok=True, exceeds_limit=False, files=pfs,
        )
        j = Journal(root, plan)
        try:
            if active_count == 0:
                j.mark(pfs[0], "VERIFIED")
            if completed_sample > 0:
                with j._conn:
                    j._conn.execute(
                        "INSERT INTO samples VALUES(?,?,?)",
                        (time.time() - 10.0, completed_sample, completed_sample),
                    )
        finally:
            j.close()

        diag = diagnose(root)
        eta = diag["eta_seconds"]
        if active_count == 0 or has_unknown_active or completed_sample == 0:
            assert eta is None
        else:
            assert isinstance(eta, int) and eta >= 1


@PURE_SETTINGS
@given(limit=st.integers(1, 8), size=st.integers(0, 64))
def test_discovery_bounds_tasks_and_preserves_order(limit, size):
    import asyncio

    from cmipget.discovery.nodes import gather_bounded

    async def run():
        workers = set()

        async def process(index):
            workers.add(asyncio.current_task())
            if index % 2:
                await asyncio.sleep(0)
            return index

        assert await gather_bounded(limit, iter(range(size)), process) == list(range(size))
        assert len(workers) <= limit

    asyncio.run(run())
