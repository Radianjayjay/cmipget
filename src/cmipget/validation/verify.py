from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlparse

from cmipget.jobs.journal import writer_lock
from cmipget.models import (
    DatasetRecord,
    DownloadPlan,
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
)
from cmipget.output.postprocess import FileValidator, resolve_validator
from cmipget.planning.layout import _safe_filename
from cmipget.planning.planner import build_plan, plan_totals
from cmipget.transfer.mirrors import (
    MirrorRule,
    load_local_roots,
)
from cmipget.validation.checksum import _file_matches_local, compute_sha256
from cmipget.validation.manifest import _CMIP_FN_RE, _SHA256_RE, write_manifest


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

    try:
        with writer_lock(root):
            return _adopt(
                root, urls_file, project, layout, local_roots, mirror_rules, compute_checksums
            )
    except BlockingIOError as exc:
        raise ValueError("Output directory is busy. Retry adoption after the transfer.") from exc


def _adopt(root, urls_file, project, layout, local_roots, mirror_rules, compute_checksums):
    existing: dict[str, list[Path]] = {}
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
                        existing.setdefault(fn, []).append(res)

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

    listed_digests: set[str] = set()
    seen_local: set[Path] = set()
    skipped: list[FileDownloadResult] = []
    for pf in plan.files:
        listed = bool(pf.sha256)
        candidates = existing.get(pf.filename, [])
        if len(candidates) > 1:
            paths = ", ".join(sorted(str(f.relative_to(root)) for f in candidates))
            raise ValueError(f"Ambiguous URL target {pf.filename}: {paths}")
        loc = candidates[0] if candidates else None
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
            if listed:
                listed_digests.add(pf.dest_path)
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

    for loc in sorted(path for group in existing.values() for path in group):
        fn = loc.name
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

    plan = plan.model_copy(
        update=plan_totals(plan.files, plan.free_disk_bytes, plan.max_total_gb, plan.notices)
    )
    if pre_dirty > 0:
        plan.notices.append(f"Filtered {pre_dirty} non-NetCDF/directory URL(s) from URL list.")
    if skipped:
        write_manifest(root, plan, skipped, adopted_digests=listed_digests)
    return plan
