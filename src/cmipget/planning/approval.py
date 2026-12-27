"""Frozen plans, approvals and shared transfer checks."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from cmipget.core.paths import _assert_no_symlink_components
from cmipget.core.space import _free_disk_bytes, _transfer_limits
from cmipget.core.storage import _atomic_write_json, default_jobs_dir
from cmipget.models import DownloadPlan


def freeze(plan: DownloadPlan) -> str:
    if plan.deferred_repair:
        raise ValueError("Use repair for deferred plans")
    body = plan.model_dump_json(indent=2)
    key, folder = hashlib.sha256(body.encode()).hexdigest(), default_jobs_dir() / ".plans"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not (path := folder / f"{key}.json").exists():
        _atomic_write_json(path, body, mode=0o400)
    return key
def saved(key: str, approve: bool = False, yes: bool = False):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("Invalid plan ID")
    folder = default_jobs_dir() / ".plans"
    pfile, marker = folder / f"{key}.json", folder / f"{key}.approved"
    if pfile.is_symlink() or marker.is_symlink():
        raise ValueError("Refusing symlinked plan or approval file")
    if hashlib.sha256(raw := pfile.read_bytes()).hexdigest() != key:
        raise ValueError("Saved plan changed. Create a new plan.")
    plan = DownloadPlan.model_validate_json(raw)
    done = marker.is_file() and marker.read_text() == key
    if approve and not done:
        validate(plan)
        if plan.exceeds_limit and not yes:
            raise ValueError("confirmation_required: " + plan.confirmation_reason())
        _atomic_write_json(marker, key, mode=0o400)
        done = True
    return plan, done
def refresh_space(plan: DownloadPlan) -> DownloadPlan:
    free = _free_disk_bytes(Path(plan.output_dir))
    unk = any(f.size_bytes is None and f.status == "download" for f in plan.files)
    ok, _ = _transfer_limits(free, plan.bytes_to_download, None, unk, plan.files_to_download)
    return plan.model_copy(update={"disk_ok": ok, "free_disk_bytes": free})
def validate(plan: DownloadPlan) -> None:
    plan.check_coverage()
    if not plan.files or len(plan.files) != plan.total_files:
        raise ValueError("Empty or incomplete plan")
    root = Path(plan.output_dir)
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("Output path changed")
    checked = {root}
    for f in plan.files:
        dest = _assert_no_symlink_components(Path(f.dest_path), root, checked_dirs=checked)
        if dest == root:
            raise ValueError(f"Destination path cannot equal output_dir: {f.dest_path}")
        if f.status == "download" and not f.urls:
            raise ValueError(f"No eligible route for {f.filename}")
    if not refresh_space(plan).disk_ok:
        raise ValueError("insufficient_disk_space")
def transfer_blocker(plan: DownloadPlan) -> str | None:
    plan.check_coverage()
    if plan.files_to_download and not plan.disk_ok:
        return "insufficient_disk_space"
    return "confirmation_required" if plan.exceeds_limit else None
