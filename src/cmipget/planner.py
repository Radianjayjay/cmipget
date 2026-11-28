from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from cmipget.models import (
    CloudStoreRecord,
    DatasetRecord,
    DownloadPlan,
    DownloadReport,
    FileAsset,
    Layout,
    PlannedFile,
    Query,
    SearchResult,
    VerifyFileResult,
    VerifyReport,
    parse_year_range,
)
from cmipget.semantics import file_overlaps_years
from cmipget.sources import (
    MirrorRule,
    expand_mirror_urls,
    file_lock,
    find_in_local_roots,
    has_control_chars,
    load_local_roots,
)

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DISK_BUFFER_BYTES = 100 * 1024 * 1024


def _safe_segment(val: str | None, fallback: str = "unknown") -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", (val or "").strip()).strip(".")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def _safe_filename(filename: str) -> str:
    if has_control_chars(filename):
        raise ValueError(f"Unsafe control characters in filename: {filename!r}")
    name = PurePosixPath(filename.replace("\\", "/")).name
    if not name or name in (".", ".."):
        raise ValueError(f"Invalid filename: {filename!r}")
    return name


def _safe_drs_relpath(local_path: str) -> Path:
    if has_control_chars(local_path):
        raise ValueError(f"Unsafe control characters in DRS path: {local_path!r}")
    posix = PurePosixPath(local_path.replace("\\", "/"))
    if posix.is_absolute():
        raise ValueError(f"Unsafe absolute DRS path: {local_path!r}")
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts or any(p == ".." or ":" in p for p in parts):
        raise ValueError(f"Unsafe DRS path traversal: {local_path!r}")
    return Path(*parts)


def _compact_relpath(dataset: DatasetRecord, filename: str) -> Path:
    return (
        Path(_safe_segment(dataset.project))
        / _safe_segment(dataset.experiment_id)
        / _safe_segment(dataset.variable_id)
        / _safe_segment(dataset.source_id)
        / filename
    )


def _assert_no_symlink_components(cand: Path, root: Path) -> Path:
    cur = cand
    while cur != root and cur.parent != cur:
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink in destination path: {cur}")
        cur = cur.parent
    dest = cand.resolve()
    if not dest.is_relative_to(root):
        raise ValueError(f"Destination path escapes output_dir: {dest}")
    return dest


def resolve_dest_path(
    output_dir: Path,
    layout: Layout,
    dataset: DatasetRecord,
    asset: FileAsset,
) -> Path:
    """Resolve and validate the local destination path under output_dir."""
    root = output_dir.resolve()
    filename = _safe_filename(asset.filename)
    if layout == "flat":
        cand = root / filename
    elif layout == "drs" and asset.local_path:
        cand = root / _safe_drs_relpath(asset.local_path)
    else:
        cand = root / _compact_relpath(dataset, filename)
    return _assert_no_symlink_components(cand, root)


def compute_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute SHA-256 hex digest using streaming reads."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def _free_disk_bytes(target_dir: Path) -> int:
    anchor = target_dir.resolve()
    while not anchor.exists() and anchor.parent != anchor:
        anchor = anchor.parent
    return shutil.disk_usage(anchor).free


def _file_matches_local(
    path: Path,
    size_bytes: int | None,
    sha256: str | None,
    *,
    verify_existing: bool,
) -> bool:
    if not path.is_file():
        return False
    actual_size = path.stat().st_size
    size_ok = size_bytes is None or actual_size == size_bytes
    if verify_existing and sha256:
        return size_ok and compute_sha256(path) == sha256.lower()
    return size_bytes is not None and actual_size == size_bytes


def _manifest_lock(output_dir: Path) -> AbstractContextManager[None]:
    """Serialize read-modify-write updates to manifest.json in output_dir."""
    return file_lock(output_dir / ".cmipget.lock")


def build_plan(
    query: Query,
    search_result: SearchResult,
    output_dir: str | Path,
    *,
    layout: Layout = "compact",
    max_total_gb: float | None = None,
    verify_existing: bool = True,
    mirrors: list[MirrorRule] | None = None,
    local_roots: list[Path] | None = None,
) -> DownloadPlan:
    """Turn a SearchResult into a deduplicated, size-checked DownloadPlan."""
    if max_total_gb is not None and max_total_gb < 0:
        raise ValueError(f"max_total_gb must be >= 0, got {max_total_gb}")
    out_path = Path(output_dir).expanduser().resolve()
    year_range = parse_year_range(query.years)

    planned: list[PlannedFile] = []
    planned_by_dest: dict[str, PlannedFile] = {}
    raw_urls_by_dest: dict[str, list[str]] = {}
    local_path_by_dest: dict[str, str | None] = {}
    globus_urls: list[str] = []
    kerchunk_urls: list[str] = []
    plan_notices = list(search_result.notices)

    for ds in search_result.datasets:
        ds_has_matching_asset = False
        for asset in ds.files:
            file_span = (
                (asset.start_year, asset.end_year)
                if asset.start_year is not None and asset.end_year is not None
                else None
            )
            if not file_overlaps_years(file_span, year_range):
                continue
            ds_has_matching_asset = True

            dest = resolve_dest_path(out_path, layout, ds, asset)
            dest_str = str(dest)
            raw_urls: list[str] = []
            for u in [asset.href, *asset.alternate_urls]:
                if u not in raw_urls:
                    raw_urls.append(u)
            urls = expand_mirror_urls(raw_urls, asset.local_path, mirrors) if mirrors else raw_urls

            if dest_str in planned_by_dest:
                existing = planned_by_dest[dest_str]
                ex_sha = existing.sha256.lower() if existing.sha256 else None
                as_sha = asset.sha256.lower() if asset.sha256 else None
                if ex_sha and as_sha and ex_sha != as_sha:
                    plan_notices.append(
                        f"Skipped conflicting duplicate target {dest.name} "
                        f"(SHA-256 mismatch: {ex_sha[:12]} vs {as_sha[:12]})."
                    )
                    continue
                merged_raw = list(raw_urls_by_dest.get(dest_str, []))
                for u in raw_urls:
                    if u not in merged_raw:
                        merged_raw.append(u)
                raw_urls_by_dest[dest_str] = merged_raw
                merged_lp = local_path_by_dest.get(dest_str) or asset.local_path
                local_path_by_dest[dest_str] = merged_lp
                existing.urls = (
                    expand_mirror_urls(merged_raw, merged_lp, mirrors) if mirrors else merged_raw
                )
                backfilled = False
                if existing.sha256 is None and asset.sha256 is not None:
                    existing.sha256 = asset.sha256
                    backfilled = True
                if existing.size_bytes is None and asset.size_bytes is not None:
                    existing.size_bytes = asset.size_bytes
                    backfilled = True
                if existing.tracking_id is None and asset.tracking_id is not None:
                    existing.tracking_id = asset.tracking_id
                if existing.pid is None and ds.pid is not None:
                    existing.pid = ds.pid
                if existing.source != "stac" and asset.source == "stac":
                    existing.source = "stac"
                if backfilled and existing.status in ("skip_verified", "skip_local"):
                    check_p = (
                        Path(existing.local_source_path)
                        if existing.status == "skip_local" and existing.local_source_path
                        else dest
                    )
                    if not _file_matches_local(
                        check_p,
                        existing.size_bytes,
                        existing.sha256,
                        verify_existing=verify_existing,
                    ):
                        existing.status = "download"
                        existing.local_source_path = None
                continue

            status: str = "download"
            local_src: str | None = None
            src_label = asset.source
            if _file_matches_local(
                dest, asset.size_bytes, asset.sha256, verify_existing=verify_existing
            ):
                status = "skip_verified"
            elif local_roots:
                pool_match = find_in_local_roots(
                    local_roots,
                    filename=dest.name,
                    local_path=asset.local_path,
                    compact_relpath=_compact_relpath(ds, dest.name),
                )
                if pool_match and _file_matches_local(
                    pool_match, asset.size_bytes, asset.sha256, verify_existing=verify_existing
                ):
                    status = "skip_local"
                    local_src = str(pool_match)
                    src_label = "local_pool"

            pf = PlannedFile(
                dataset_id=ds.id,
                project=ds.project,
                source_id=ds.source_id,
                experiment_id=ds.experiment_id,
                variable_id=ds.variable_id,
                filename=dest.name,
                dest_path=dest_str,
                urls=urls,
                size_bytes=asset.size_bytes,
                sha256=asset.sha256,
                tracking_id=asset.tracking_id,
                pid=ds.pid,
                source=src_label,
                local_source_path=local_src,
                status=status,  # type: ignore[arg-type]
            )
            planned.append(pf)
            planned_by_dest[dest_str] = pf
            raw_urls_by_dest[dest_str] = raw_urls
            local_path_by_dest[dest_str] = asset.local_path

        if ds_has_matching_asset or not ds.files:
            if ds.globus_url and ds.globus_url not in globus_urls:
                globus_urls.append(ds.globus_url)
            if ds.kerchunk_url and ds.kerchunk_url not in kerchunk_urls:
                kerchunk_urls.append(ds.kerchunk_url)

    unknown_size = sum(1 for f in planned if f.status == "download" and f.size_bytes is None)
    if unknown_size > 0:
        plan_notices.append(
            f"{unknown_size} planned file(s) have unknown size_bytes "
            "(excluded from bytes_to_download and --max-gb)."
        )

    files_to_download = sum(1 for f in planned if f.status == "download")
    files_reused_local = sum(1 for f in planned if f.status == "skip_local")
    files_skipped = len(planned) - files_to_download
    total_bytes = sum(f.size_bytes or 0 for f in planned)
    bytes_to_download = sum(f.size_bytes or 0 for f in planned if f.status == "download")
    free_bytes = _free_disk_bytes(out_path)
    disk_ok = bytes_to_download == 0 or free_bytes > bytes_to_download + _DISK_BUFFER_BYTES
    exceeds_limit = max_total_gb is not None and bytes_to_download > max_total_gb * (1024**3)

    return DownloadPlan(
        query=query,
        output_dir=str(out_path),
        layout=layout,
        total_files=len(planned),
        files_to_download=files_to_download,
        files_skipped=files_skipped,
        files_reused_local=files_reused_local,
        total_bytes=total_bytes,
        bytes_to_download=bytes_to_download,
        free_disk_bytes=free_bytes,
        disk_ok=disk_ok,
        exceeds_limit=exceeds_limit,
        max_total_gb=max_total_gb,
        warnings=search_result.warnings,
        hints=search_result.hints,
        notices=plan_notices,
        files=planned,
        globus_urls=globus_urls,
        kerchunk_urls=kerchunk_urls,
    )


def _atomic_write_manifest(output_dir: Path, payload: dict[str, object]) -> Path:
    manifest_path = output_dir / "manifest.json"
    output_dir.mkdir(parents=True, exist_ok=True)
    if manifest_path.is_symlink():
        raise ValueError(f"Refusing to write manifest over symlink: {manifest_path}")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output_dir,
            prefix=".manifest.json.",
            suffix=".tmp",
            delete=False,
            mode="w",
            encoding="utf-8",
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(json.dumps(payload, indent=2))
        os.replace(tmp_path, manifest_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return manifest_path


def _load_manifest_entries(manifest_path: Path) -> dict[str, dict[str, object]]:
    entries: dict[str, dict[str, object]] = {}
    if manifest_path.is_file():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(old, dict) and isinstance(old.get("files"), dict):
                entries.update(old["files"])
                return entries
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
        backup = manifest_path.with_name(f"manifest.json.corrupt.{int(time.time())}")
        try:
            manifest_path.replace(backup)
        except OSError:
            pass
    return entries


def _manifest_key(root: Path, dest_str: str) -> str:
    p = Path(dest_str).resolve()
    if p.is_relative_to(root):
        return p.relative_to(root).as_posix()
    return str(p)


def write_manifest(output_dir: Path, plan: DownloadPlan, report: DownloadReport) -> Path:
    """Persist or incrementally merge manifest.json in output_dir under directory lock."""
    root = output_dir.resolve()
    manifest_path = root / "manifest.json"
    with _manifest_lock(root):
        entries = _load_manifest_entries(manifest_path)
        plan_by_dest = {f.dest_path: f for f in plan.files}
        for res in report.results:
            if res.status not in ("downloaded", "skipped"):
                continue
            pf = plan_by_dest.get(res.planned_dest_path or res.dest_path)
            sha = res.sha256 if res.sha256 is not None else (pf.sha256 if pf else None)
            mkey = _manifest_key(root, res.dest_path)
            legacy_abs = str((root / mkey).resolve())
            if mkey != legacy_abs:
                entries.pop(legacy_abs, None)
            entries[mkey] = {
                "filename": res.filename,
                "dest_path": mkey,
                "dataset_id": pf.dataset_id if pf else None,
                "project": pf.project if pf else None,
                "source_id": pf.source_id if pf else None,
                "experiment_id": pf.experiment_id if pf else None,
                "variable_id": pf.variable_id if pf else None,
                "size_bytes": res.size_bytes,
                "sha256": sha,
                "tracking_id": pf.tracking_id if pf else None,
                "source": pf.source if pf else res.source,
                "url_used": res.url_used or (pf.urls[0] if pf and pf.urls else None),
                "status": res.status,
            }

        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "output_dir": str(root),
            "files": entries,
        }
        return _atomic_write_manifest(root, payload)


def resolve_cloud_dest_path(
    output_dir: Path,
    layout: Layout,
    store: CloudStoreRecord,
    *,
    years: str | None = None,
) -> tuple[Path, Path]:
    """Compute and validate a safe destination NetCDF path for a cloud Zarr export."""
    root = output_dir.expanduser().resolve()
    yr = parse_year_range(years)
    yr_tag = f"_{yr[0]}-{yr[1]}" if yr else ""
    base = (
        f"{_safe_segment(store.variable_id)}_{_safe_segment(store.table_id)}_"
        f"{_safe_segment(store.source_id)}_{_safe_segment(store.experiment_id)}_"
        f"{_safe_segment(store.member_id)}_{_safe_segment(store.grid_label)}"
        f"{yr_tag}_{store.provider}.nc"
    )
    filename = _safe_filename(base)
    if layout == "flat":
        cand = root / filename
    elif layout == "drs":
        cand = (
            root
            / _safe_segment(store.project)
            / _safe_segment(store.activity_id or "CMIP")
            / _safe_segment(store.institution_id or "unknown")
            / _safe_segment(store.source_id)
            / _safe_segment(store.experiment_id)
            / _safe_segment(store.member_id)
            / _safe_segment(store.table_id)
            / _safe_segment(store.variable_id)
            / _safe_segment(store.grid_label)
            / _safe_segment(store.version or "latest")
            / filename
        )
    else:
        cand = (
            root
            / _safe_segment(store.project)
            / _safe_segment(store.experiment_id)
            / _safe_segment(store.variable_id)
            / _safe_segment(store.source_id)
            / filename
        )

    return root, _assert_no_symlink_components(cand, root)


def write_cloud_manifest_entry(
    output_dir: Path,
    *,
    store: CloudStoreRecord,
    dest: Path,
    size_bytes: int,
    sha256: str,
    source: str,
    note: str,
) -> Path:
    """Merge a cloud Zarr export record into output_dir/manifest.json under directory lock."""
    root = output_dir.expanduser().resolve()
    dest_res = dest.resolve()
    if not dest_res.is_relative_to(root):
        raise ValueError(f"Cloud manifest path escapes output_dir: {dest}")
    manifest_path = root / "manifest.json"
    with _manifest_lock(root):
        entries = _load_manifest_entries(manifest_path)
        mkey = _manifest_key(root, str(dest_res))
        entries.pop(str(dest_res), None)
        entries[mkey] = {
            "filename": dest_res.name,
            "dest_path": mkey,
            "dataset_id": store.zstore,
            "project": store.project,
            "source_id": store.source_id,
            "experiment_id": store.experiment_id,
            "variable_id": store.variable_id,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "tracking_id": None,
            "source": source,
            "zstore": store.zstore,
            "note": note,
            "url_used": store.https_url,
            "status": "downloaded",
        }
        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "output_dir": str(root),
            "files": entries,
        }
        return _atomic_write_manifest(root, payload)


def verify_manifest(
    target: str | Path,
    *,
    local_roots: list[str] | None = None,
) -> VerifyReport:
    """Verify downloaded (or reused local-pool) files recorded in manifest.json."""
    p = Path(target).expanduser().resolve()
    manifest_path = p / "manifest.json" if p.is_dir() else p
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")

    root = manifest_path.parent.resolve()
    allowed_roots = [root, *load_local_roots(local_roots)]

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid manifest format: {manifest_path}")
    files_map = data.get("files") or {}
    if not isinstance(files_map, dict):
        raise ValueError(f"Invalid manifest 'files' map: {manifest_path}")

    results: list[VerifyFileResult] = []
    ok_count = 0
    failed_count = 0

    for dest_str, meta in files_map.items():
        if not isinstance(meta, dict):
            raise ValueError(f"Invalid manifest entry for {dest_str!r}")
        raw_dest = Path(dest_str)
        dest = (raw_dest if raw_dest.is_absolute() else (root / raw_dest)).resolve()
        if not any(dest.is_relative_to(ar) for ar in allowed_roots):
            if meta.get("source") == "local_pool":
                raise ValueError(
                    f"Manifest path escapes output directory: {dest_str} "
                    "(reused from local pool; pass --local-root or set CMIPGET_LOCAL_ROOTS)"
                )
            raise ValueError(f"Manifest path escapes output directory: {dest_str}")
        filename = str(meta.get("filename") or dest.name)
        expected_size = meta.get("size_bytes")
        expected_sha = meta.get("sha256")
        file_source = str(meta["source"]) if meta.get("source") is not None else None

        if not dest.is_file():
            failed_count += 1
            results.append(
                VerifyFileResult(
                    filename=filename,
                    dest_path=dest_str,
                    status="missing",
                    expected_sha256=expected_sha,
                    source=file_source,
                )
            )
            continue

        if expected_size is not None and dest.stat().st_size != int(expected_size):
            failed_count += 1
            results.append(
                VerifyFileResult(
                    filename=filename,
                    dest_path=dest_str,
                    status="size_mismatch",
                    expected_sha256=expected_sha,
                    source=file_source,
                )
            )
            continue

        if not expected_sha:
            ok_count += 1
            results.append(
                VerifyFileResult(
                    filename=filename,
                    dest_path=dest_str,
                    status="no_checksum",
                    source=file_source,
                )
            )
            continue

        actual_sha = compute_sha256(dest)
        if actual_sha != str(expected_sha).lower():
            failed_count += 1
            results.append(
                VerifyFileResult(
                    filename=filename,
                    dest_path=dest_str,
                    status="checksum_mismatch",
                    expected_sha256=expected_sha,
                    actual_sha256=actual_sha,
                    source=file_source,
                )
            )
        else:
            ok_count += 1
            results.append(
                VerifyFileResult(
                    filename=filename,
                    dest_path=dest_str,
                    status="ok",
                    expected_sha256=expected_sha,
                    actual_sha256=actual_sha,
                    source=file_source,
                )
            )

    return VerifyReport(
        manifest_path=str(manifest_path),
        total=len(results),
        ok=ok_count,
        failed=failed_count,
        results=results,
    )
