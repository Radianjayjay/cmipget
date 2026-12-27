from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from cmipget import models as m
from cmipget.core.paths import _assert_no_symlink_components, is_safe_nc_name, safe_rel_path
from cmipget.core.security import has_control_chars

_SAFE_SEG_RE = re.compile(r"[^A-Za-z0-9._-]+")
def _seg(val: str | None, fallback: str = "unknown") -> str:
    c = _SAFE_SEG_RE.sub("_", (val or "").strip()).strip(".")
    return c if c and c not in (".", "..") else fallback
def _safe_filename(filename: str) -> str:
    if has_control_chars(filename):
        raise ValueError(f"Unsafe control characters in filename: {filename!r}")
    name = (
        filename if "/" not in filename and "\\" not in filename
        else PurePosixPath(filename.replace("\\", "/")).name
    )
    if not name or name in (".", "..") or ":" in name:
        raise ValueError(f"Invalid filename: {filename!r}")
    return name
def _compact_relpath(r: m.DatasetRecord | m.CloudStoreRecord, fn: str) -> Path:
    return Path(_seg(r.project), _seg(r.experiment_id), _seg(r.variable_id), _seg(r.source_id), fn)
def resolve_dest_path(
    output_dir: Path, layout: m.Layout, ds: m.DatasetRecord, asset: m.FileAsset,
    *, checked_dirs: set[Path] | None = None,
) -> Path:
    root = output_dir if checked_dirs and output_dir in checked_dirs else output_dir.resolve()
    fn = _safe_filename(asset.filename)
    if layout == "drs" and asset.local_path:
        rel = safe_rel_path(asset.local_path)
        if rel is None or rel.name != fn or not is_safe_nc_name(rel.name):
            raise ValueError(f"Unsafe DRS path: {asset.local_path!r}")
        cand = root / rel
    else:
        cand = root / (fn if layout == "flat" else _compact_relpath(ds, fn))
    return _assert_no_symlink_components(cand, root, checked_dirs=checked_dirs)
def resolve_cloud_dest_path(
    output_dir: Path, layout: m.Layout, s: m.CloudStoreRecord, *, years: str | None = None
) -> tuple[Path, Path]:
    root, yr = output_dir.expanduser().resolve(), m.parse_year_range(years)
    parts = (s.variable_id, s.table_id, s.source_id, s.experiment_id, s.member_id, s.grid_label)
    tag = f"_{yr[0]}-{yr[1]}" if yr else ""
    fn = _safe_filename(f"{'_'.join(map(_seg, parts))}{tag}_{s.provider}.nc")
    if layout == "drs":
        drs = (s.project, s.activity_id or "CMIP", s.institution_id or "unknown", s.source_id,
               s.experiment_id, s.member_id, s.table_id, s.variable_id, s.grid_label,
               s.version or "latest")
        cand = root.joinpath(*map(_seg, drs), fn)
    else:
        cand = root / (fn if layout == "flat" else _compact_relpath(s, fn))
    return root, _assert_no_symlink_components(cand, root)
