from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from cmipget.core.paths import _assert_no_symlink_components
from cmipget.core.security import has_control_chars
from cmipget.models import (
    CloudStoreRecord,
    DatasetRecord,
    FileAsset,
    Layout,
    parse_year_range,
)

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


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
