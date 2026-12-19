from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import time
from collections.abc import Sequence
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from cmipget.models import (
    CloudStoreRecord,
    DatasetRecord,
    DownloadPlan,
    DownloadReport,
    FileAsset,
    FileDownloadResult,
    Layout,
    PlannedFile,
    Query,
    SearchResult,
    SingleProject,
    ValidationOutcome,
    VerifyFileResult,
    VerifyReport,
    parse_year_range,
)
from cmipget.postprocess import FileValidator, resolve_validator
from cmipget.semantics import file_overlaps_years
from cmipget.sources import (
    MirrorRule,
    expand_mirror_urls,
    file_lock,
    find_in_local_roots,
    has_control_chars,
    load_local_roots,
    sanitize_download_urls,
)

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DISK_BUFFER_BYTES = 100 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CMIP_FN_RE = re.compile(
    r"^([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_"
    r"(r\d+i\d+(?:[a-z]+)?p\d+f\d+)_([A-Za-z0-9-]+)(?:_[^.]+)?\.nc$"
)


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


def _transfer_limits(
    free: int, size: int, max_gb: float | None, unknown: bool
) -> tuple[bool, bool]:
    if max_gb is not None and (not math.isfinite(max_gb) or max_gb < 0):
        raise ValueError("max_total_gb must be finite and non-negative")
    disk_ok = (size == 0 and not unknown) or free > size + _DISK_BUFFER_BYTES
    return disk_ok, max_gb is not None and (unknown or size > max_gb * 1024**3)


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
    dirty_dropped = 0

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
            expanded = (
                expand_mirror_urls(raw_urls, asset.local_path, mirrors) if mirrors else raw_urls
            )
            urls, dropped = sanitize_download_urls(expanded, filename=dest.name, allow_private=True)
            dirty_dropped += len(dropped)

            if dest_str in planned_by_dest:
                existing = planned_by_dest[dest_str]
                ex_sha = existing.sha256.lower() if existing.sha256 else None
                as_sha = asset.sha256.lower() if asset.sha256 else None
                if (
                    existing.size_bytes is not None
                    and asset.size_bytes is not None
                    and existing.size_bytes != asset.size_bytes
                ) or (
                    any(
                        a and b and a != b
                        for a, b in (
                            (existing.dataset_version, ds.version),
                            (existing.member, ds.variant_label),
                            (existing.grid, ds.grid_label),
                            (existing.source_id, ds.source_id),
                            (existing.variable_id, ds.variable_id),
                            (existing.experiment_id, ds.experiment_id),
                            (existing.tracking_id, asset.tracking_id),
                            (existing.project, ds.project),
                        )
                    )
                ):
                    plan_notices.append(
                        f"Skipped conflicting duplicate target {dest.name} "
                        "(size or identity mismatch)."
                    )
                    continue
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
                cand_merged = (
                    expand_mirror_urls(merged_raw, merged_lp, mirrors) if mirrors else merged_raw
                )
                existing.urls, _ = sanitize_download_urls(
                    cand_merged, filename=dest.name, allow_private=True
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
                    local_size = pool_match.stat().st_size

            pf = PlannedFile(
                dataset_id=ds.id,
                discovery_node=ds.discovery_node,
                dataset_version=ds.version,
                member=ds.variant_label,
                grid=ds.grid_label,
                project=ds.project,
                source_id=ds.source_id,
                experiment_id=ds.experiment_id,
                variable_id=ds.variable_id,
                filename=dest.name,
                dest_path=dest_str,
                urls=urls,
                size_bytes=local_size if status == "skip_local" else asset.size_bytes,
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

    if dirty_dropped > 0:
        plan_notices.append(
            f"Filtered {dirty_dropped} malformed/dirty candidate URL(s) during planning."
        )
    unknown_size = sum(1 for f in planned if f.status == "download" and f.size_bytes is None)
    if unknown_size > 0:
        plan_notices.append(
            f"{unknown_size} planned file(s) have unknown size_bytes "
            "(excluded from byte totals, confirmation required when a limit is set)."
        )

    files_to_download = sum(1 for f in planned if f.status == "download")
    files_reused_local = sum(1 for f in planned if f.status == "skip_local")
    files_skipped = len(planned) - files_to_download
    total_bytes = sum(f.size_bytes or 0 for f in planned)
    bytes_to_download = sum(f.size_bytes or 0 for f in planned if f.status == "download")
    free_bytes = _free_disk_bytes(out_path)
    disk_ok, exceeds_limit = _transfer_limits(
        free_bytes, bytes_to_download, max_total_gb, bool(unknown_size)
    )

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


def write_manifest(
    output_dir: Path,
    plan: DownloadPlan,
    report: DownloadReport | Sequence[FileDownloadResult],
    plan_by_dest: dict[str, PlannedFile] | None = None,
) -> Path:
    """Persist or incrementally merge manifest.json in output_dir under directory lock."""
    root = output_dir.resolve()
    manifest_path = root / "manifest.json"
    items = report.results if isinstance(report, DownloadReport) else report
    with _manifest_lock(root):
        entries = _load_manifest_entries(manifest_path)
        if plan_by_dest is None:
            plan_by_dest = {f.dest_path: f for f in plan.files}
        for res in items:
            if res.status not in ("downloaded", "skipped"):
                continue
            pf = plan_by_dest.get(res.planned_dest_path or res.dest_path)
            sha = res.sha256 if res.sha256 is not None else (pf.sha256 if pf else None)
            mkey = _manifest_key(root, res.dest_path)
            legacy_abs = str((root / mkey).resolve())
            previous = entries.get(mkey) or entries.get(legacy_abs)
            if mkey != legacy_abs:
                entries.pop(legacy_abs, None)
            entry: dict[str, object] = {
                "filename": res.filename,
                "dest_path": mkey,
                "dataset_id": pf.dataset_id if pf else None,
                "pid": pf.pid if pf else None,
                "dataset_version": pf.dataset_version if pf else None,
                "member": pf.member if pf else None,
                "grid": pf.grid if pf else None,
                "tracking_id": pf.tracking_id if pf else None,
                "recorded_at": datetime.now(timezone.utc).isoformat()
                if res.status == "downloaded"
                else None,
                "discovery_node": pf.discovery_node if pf else None,
                "project": pf.project if pf else None,
                "source_id": pf.source_id if pf else None,
                "experiment_id": pf.experiment_id if pf else None,
                "variable_id": pf.variable_id if pf else None,
                "size_bytes": res.size_bytes,
                "sha256": sha,
                "source": res.source,
                "url_used": res.url_used,
                "status": res.status,
            }
            if res.status == "skipped" and sha and previous and previous.get("sha256") == sha:
                for field in ("recorded_at", "url_used", "source", "discovery_node"):
                    entry[field] = previous.get(field)
                if previous.get("readability") == "unavailable":
                    entry["readability"] = "unavailable"
            if res.readability is not None:
                entry["readability"] = res.readability
            entries[mkey] = entry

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
    validator: FileValidator | None = None,
    validate_netcdf: bool = False,
    validate_cmd: str | None = None,
    size_only: bool = False,
) -> VerifyReport:
    """Verify downloaded (or reused local-pool) files recorded in manifest.json."""
    active_val = resolve_validator(
        validator=validator, validate_netcdf=validate_netcdf, validate_cmd=validate_cmd
    )
    p = Path(target).expanduser().resolve()
    manifest_path = p / "manifest.json" if p.is_dir() else p
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")

    root = manifest_path.parent.resolve()
    allowed_roots = [root, *load_local_roots(local_roots)]

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid manifest format: {manifest_path}")
    files_map = data.get("files")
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
        var_id = str(meta["variable_id"]) if meta.get("variable_id") is not None else None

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

        actual_sha = compute_sha256(dest) if expected_sha and not size_only else None
        if actual_sha and actual_sha != str(expected_sha).lower():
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
            continue

        base_status = "ok" if actual_sha else "no_checksum"
        if size_only and expected_size is not None:
            base_status = "size_ok"
        readability: ValidationOutcome | None = (
            "unavailable" if meta.get("readability") == "unavailable" else None
        )
        detail = None
        if active_val is not None:
            import inspect

            vres = active_val(dest, var_id)
            if inspect.isawaitable(vres):
                if inspect.iscoroutine(vres):
                    vres.close()
                raise TypeError("Async validator cannot be used in synchronous verify_manifest().")
            readability, detail = vres.status, vres.detail
            if vres.status == "corrupt":
                base_status = "corrupt"

        if base_status == "corrupt":
            failed_count += 1
        elif base_status == "ok":
            ok_count += 1
        results.append(
            VerifyFileResult(
                filename=filename,
                dest_path=dest_str,
                status=base_status,  # type: ignore[arg-type]
                expected_sha256=expected_sha,
                actual_sha256=actual_sha,
                source=file_source,
                readability=readability,
                detail=detail,
            )
        )

    return VerifyReport(
        no_checksum=sum(r.status == "no_checksum" for r in results),
        size_ok=sum(r.status == "size_ok" for r in results),
        checks_pending=sum(r.readability == "unavailable" for r in results),
        manifest_path=str(manifest_path),
        total=len(results),
        ok=ok_count,
        failed=failed_count,
        results=results,
    )


def adopt_directory(
    output_dir: str | Path,
    *,
    urls_file: str | Path | None = None,
    project: SingleProject = "cmip6",
    layout: Layout = "compact",
    local_roots: list[str] | None = None,
    mirror_rules: list[MirrorRule] | None = None,
    compute_checksums: bool = False,
) -> DownloadPlan:
    """Adopt an existing CMIP directory and/or urls/aria2c file into a DownloadPlan."""
    raw_out = Path(output_dir).expanduser()
    if raw_out.is_symlink():
        raise ValueError(f"Refusing symlink output_dir: {output_dir}")
    root = raw_out.resolve()

    existing: dict[str, Path] = {}
    if root.exists():
        for dirpath, _dirs, fnames in os.walk(root, followlinks=False):
            dp = Path(dirpath)
            for fn in fnames:
                if fn.startswith(".") or not fn.endswith(".nc") or ".part" in fn:
                    continue
                cand = dp / fn
                if not cand.is_symlink() and cand.is_file():
                    res = cand.resolve()
                    if res.is_relative_to(root):
                        existing.setdefault(fn, res)

    datasets: list[DatasetRecord] = []
    pre_dirty = 0
    if urls_file is not None:
        uf = Path(urls_file).expanduser().resolve()
        if not uf.is_file():
            raise FileNotFoundError(f"URL list file not found: {uf}")
        parsed_rows: list[dict[str, object]] = []
        for raw in uf.read_text(encoding="utf-8").splitlines():
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            if raw != raw.lstrip() and parsed_rows:
                opt = raw.strip()
                if opt.startswith("out="):
                    parsed_rows[-1]["fn"] = _safe_filename(opt[4:].strip())
                elif opt.startswith(("checksum=sha-256=", "checksum=sha256=")):
                    h = opt.split("=", 2)[2].strip().lower()
                    if _SHA256_RE.fullmatch(h):
                        parsed_rows[-1]["sha"] = h
                continue
            row_urls = [u.strip() for u in raw.strip().split("\t") if u.strip()]
            if row_urls:
                parsed_rows.append({"urls": row_urls, "fn": None, "sha": None})

        for row in parsed_rows:
            r_urls = row["urls"]
            assert isinstance(r_urls, list)
            raw_fn = row["fn"] or Path(urlparse(r_urls[0]).path).name
            if not raw_fn or not str(raw_fn).endswith(".nc"):
                pre_dirty += len(r_urls)
                continue
            fn = _safe_filename(str(raw_fn))
            m = _CMIP_FN_RE.match(fn)
            datasets.append(
                DatasetRecord(
                    id=f"adopted.{project}.{fn}",
                    project=project,
                    variable_id=m.group(1) if m else fn[:-3].split("_")[0],
                    table_id=m.group(2) if m else None,
                    source_id=m.group(3) if m else None,
                    experiment_id=m.group(4) if m else None,
                    variant_label=m.group(5) if m else None,
                    grid_label=m.group(6) if m else None,
                    files=[
                        FileAsset(
                            filename=fn,
                            href=r_urls[0],
                            alternate_urls=r_urls[1:],
                            sha256=row["sha"] if isinstance(row["sha"], str) else None,
                        )
                    ],
                )
            )

    q = Query(project=project, limit=max(len(datasets), 1))
    sr_adopt = SearchResult(
        query=q, total_matched=len(datasets), returned=len(datasets), datasets=datasets
    )
    plan = build_plan(
        q,
        sr_adopt,
        root,
        layout=layout,
        mirrors=mirror_rules,
        local_roots=load_local_roots(local_roots),
    )

    seen_local: set[Path] = set()
    skipped: list[FileDownloadResult] = []
    for pf in plan.files:
        loc = existing.get(pf.filename)
        if pf.status == "download" and loc is not None:
            seen_local.add(loc)
            sha_ok = bool(
                pf.sha256
                and _file_matches_local(loc, pf.size_bytes, pf.sha256, verify_existing=True)
            )
            if sha_ok or (not pf.sha256 and loc.stat().st_size > 0):
                pf.status = "skip_verified"
                pf.dest_path = str(loc)
                pf.size_bytes = loc.stat().st_size
                if compute_checksums and not pf.sha256:
                    pf.sha256 = compute_sha256(loc)
        if pf.status in ("skip_verified", "skip_local"):
            if pf.status == "skip_verified":
                seen_local.add(Path(pf.dest_path).resolve())
            skipped.append(
                FileDownloadResult(
                    filename=pf.filename,
                    dest_path=pf.local_source_path or pf.dest_path,
                    planned_dest_path=pf.dest_path,
                    status="skipped",
                    size_bytes=pf.size_bytes,
                    sha256=pf.sha256,
                    sha256_verified=bool(pf.sha256),
                    source="local_pool" if pf.local_source_path else "local_reuse",
                    url_used=Path(pf.local_source_path).as_uri() if pf.local_source_path else None,
                )
            )

    for fn in sorted(existing):
        loc = existing[fn]
        if loc in seen_local:
            continue
        sz = loc.stat().st_size
        sha = compute_sha256(loc) if compute_checksums else None
        m = _CMIP_FN_RE.match(fn)
        pf = PlannedFile(
            dataset_id=f"adopted.{project}.{fn}",
            project=project,
            variable_id=m.group(1) if m else fn[:-3].split("_")[0],
            source_id=m.group(3) if m else None,
            experiment_id=m.group(4) if m else None,
            filename=fn,
            dest_path=str(loc),
            urls=[],
            size_bytes=sz,
            sha256=sha,
            source="local_pool",
            local_source_path=str(loc),
            status="skip_verified",
        )
        plan.files.append(pf)
        skipped.append(
            FileDownloadResult(
                filename=fn,
                dest_path=str(loc),
                planned_dest_path=str(loc),
                status="skipped",
                size_bytes=sz,
                sha256=sha,
                sha256_verified=bool(sha),
                source="local_pool",
                url_used=loc.as_uri(),
            )
        )

    plan.total_files = len(plan.files)
    plan.files_to_download = sum(1 for f in plan.files if f.status == "download")
    plan.files_skipped = plan.total_files - plan.files_to_download
    plan.files_reused_local = sum(1 for f in plan.files if f.status == "skip_local")
    plan.total_bytes = sum(f.size_bytes or 0 for f in plan.files)
    plan.bytes_to_download = sum(f.size_bytes or 0 for f in plan.files if f.status == "download")
    plan.disk_ok = (
        plan.bytes_to_download == 0
        or plan.free_disk_bytes > plan.bytes_to_download + _DISK_BUFFER_BYTES
    )
    if pre_dirty > 0:
        plan.notices.append(f"Filtered {pre_dirty} non-NetCDF/directory URL(s) from URL list.")
    if skipped:
        write_manifest(root, plan, skipped)
    return plan


def reconcile(
    paths: Sequence[str | Path], plans: Sequence[str | Path], scientific: bool = False
) -> dict:
    """Compare frozen plans with files from independent manifests, without moving data."""
    from cmipget.science import scientific_audit

    expected = {}
    for source in plans:
        document = json.loads(Path(source).expanduser().read_bytes())
        if isinstance(document, dict) and "plan_id" in document:
            document = document.get("plan")
        plan = DownloadPlan.model_validate(document)
        if len(plan.files) != plan.total_files:
            raise ValueError("Incomplete plan")
        for f in plan.files:
            if not f.sha256 or not re.fullmatch("[a-fA-F0-9]{64}", f.sha256):
                raise ValueError(f"Missing or invalid SHA-256 for {f.filename}")
            if f.filename in expected:
                raise ValueError(f"Ambiguous filename in plans: {f.filename}")
            expected[f.filename] = f
    if not expected:
        raise ValueError("Expected a nonempty frozen plan")
    roots = []
    found = set()
    extra = []
    files = {}
    for source in paths:
        p = Path(source).expanduser().resolve()
        if p.is_dir():
            p = p / "manifest.json"
        root = p.parent
        roots.append(str(root))
        data = json.loads(p.read_text(encoding="utf8"))
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            raise ValueError(f"Invalid manifest: {p}")
        for key, entry in data["files"].items():
            dest = _assert_no_symlink_components(root / key, root)
            if not isinstance(entry, dict) or dest.name != entry.get("filename", dest.name):
                raise ValueError(f"Invalid manifest entry: {key}")
            if dest.name not in expected:
                extra.append(str(dest))
                continue
            f = expected[dest.name]
            if dest.name in found or (
                entry.get("sha256") and str(entry["sha256"]).lower() != str(f.sha256).lower()
            ):
                raise ValueError(f"Duplicate or conflicting entry: {dest.name}")
            found.add(dest.name)
            files[str(dest)] = {
                **entry,
                "sha256": f.sha256,
                "size_bytes": f.size_bytes,
                "variable_id": f.variable_id,
            }
    with tempfile.TemporaryDirectory() as tmp:
        merged = Path(tmp) / "manifest.json"
        merged.write_text(json.dumps({"files": files}), encoding="utf8")
        report = verify_manifest(merged, local_roots=roots)
        requested: dict[str, set[str]] = {}
        for f in expected.values():
            if f.source_id and f.experiment_id:
                requested.setdefault(f.source_id, set()).add(f.experiment_id)
        science = (
            scientific_audit(merged, local_roots=roots, expected=requested) if scientific else None
        )
    missing = sorted(expected.keys() - found)
    ok = (
        not missing
        and not extra
        and not report.checks_pending
        and report.ok == len(expected)
        and (science is None or science["status"] == "ok")
    )
    return dict(
        status="ok" if ok else "review",
        expected=len(expected),
        verified=report.ok,
        missing=missing,
        extra=extra,
        verification=report.model_dump(mode="json", exclude={"manifest_path"}),
        science=science,
    )
