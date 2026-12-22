from __future__ import annotations

from pathlib import Path
from typing import Any

from cmipget.core.security import sanitize_download_urls
from cmipget.core.space import _free_disk_bytes, _transfer_limits
from cmipget.discovery.semantics import file_overlaps_years
from cmipget.jobs.journal import fingerprint
from cmipget.models import (
    DownloadPlan,
    Layout,
    PlannedFile,
    Query,
    SearchResult,
    parse_year_range,
)
from cmipget.planning.layout import _compact_relpath, resolve_dest_path
from cmipget.transfer.mirrors import (
    MirrorRule,
    expand_mirror_urls,
    find_in_local_roots,
)
from cmipget.validation.checksum import _file_matches_local

_UNKNOWN_SIZE_NOTICE = (
    " planned file(s) have unknown size_bytes "
    "(excluded from byte totals, confirmation required when a limit is set)."
)


def plan_totals(
    files: list[PlannedFile], free: int, max_gb: float | None, notices: list[str]
) -> dict[str, Any]:
    """Recalculate counts and limits after discovery, adoption or repair."""
    pending = reused = total = remaining = unknown = 0
    for item in files:
        total += item.size_bytes or 0
        if item.status == "download":
            pending += 1
            remaining += item.size_bytes or 0
            unknown += item.size_bytes is None
        elif item.status == "skip_local":
            reused += 1
    disk_ok, exceeds_limit = _transfer_limits(free, remaining, max_gb, bool(unknown))
    current = [note for note in notices if not note.endswith(_UNKNOWN_SIZE_NOTICE)]
    if unknown:
        current.append(f"{unknown}{_UNKNOWN_SIZE_NOTICE}")
    return dict(
        total_files=len(files),
        files_to_download=pending,
        files_skipped=len(files) - pending,
        files_reused_local=reused,
        total_bytes=total,
        bytes_to_download=remaining,
        free_disk_bytes=free,
        disk_ok=disk_ok,
        exceeds_limit=exceeds_limit,
        max_total_gb=max_gb,
        notices=current,
    )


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
            before = (
                fingerprint(dest, asset.sha256)
                if verify_existing and asset.sha256 and dest.is_file()
                else None
            )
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
                before = (
                    fingerprint(pool_match, asset.sha256)
                    if pool_match and verify_existing and asset.sha256
                    else None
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
            if status != "download":
                pf._verified = before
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
    return DownloadPlan(
        query=query,
        output_dir=str(out_path),
        layout=layout,
        **plan_totals(planned, _free_disk_bytes(out_path), max_total_gb, plan_notices),
        warnings=search_result.warnings,
        hints=search_result.hints,
        files=planned,
        globus_urls=globus_urls,
        kerchunk_urls=kerchunk_urls,
    )
