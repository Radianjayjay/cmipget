"""Frozen plans, approvals and shared transfer checks."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from cmipget.core.paths import _assert_no_symlink_components
from cmipget.core.space import _free_disk_bytes, _transfer_limits
from cmipget.core.storage import _atomic_write_json, default_jobs_dir
from cmipget.models import DownloadPlan


def _plans():
    return default_jobs_dir() / ".plans"


def freeze(plan: DownloadPlan) -> str:
    if plan.deferred_repair:
        raise ValueError("Use repair for deferred plans")
    body = plan.model_dump_json(indent=2)
    key = hashlib.sha256(body.encode()).hexdigest()
    folder = _plans()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{key}.json"
    if not path.exists():
        _atomic_write_json(path, body, mode=0o400)
    return key


def saved(key: str, approve=False, yes=False):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("Invalid plan ID")
    raw = (_plans() / f"{key}.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != key:
        raise ValueError("Saved plan changed. Create a new plan.")
    plan = DownloadPlan.model_validate_json(raw)
    marker = _plans() / f"{key}.approved"
    if approve and not (marker.is_file() and marker.read_text() == key):
        validate(plan)
        if plan.exceeds_limit and not yes:
            raise ValueError("confirmation_required: " + plan.confirmation_reason())
        _atomic_write_json(marker, key, mode=0o400)
    return plan, marker.is_file() and marker.read_text() == key


def refresh_space(plan: DownloadPlan) -> DownloadPlan:
    """Refresh volatile disk information without changing the frozen approval digest."""
    free = _free_disk_bytes(Path(plan.output_dir))
    ok, _ = _transfer_limits(
        free,
        plan.bytes_to_download,
        None,
        any(f.size_bytes is None and f.status == "download" for f in plan.files),
    )
    return plan.model_copy(update={"disk_ok": ok, "free_disk_bytes": free})


def validate(plan: DownloadPlan):
    plan.check_coverage()
    if not plan.files or len(plan.files) != plan.total_files:
        raise ValueError("Empty or incomplete plan")
    root = Path(plan.output_dir)
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("Output path changed")
    for f in plan.files:
        _assert_no_symlink_components(Path(f.dest_path), root)
        if f.status == "download" and not f.urls:
            raise ValueError(f"No eligible route for {f.filename}")
    if not refresh_space(plan).disk_ok:
        raise ValueError("insufficient_disk_space")


def transfer_blocker(plan: DownloadPlan) -> str | None:
    """Check coverage first and resolve space constraints before prompting for approval."""
    plan.check_coverage()
    if plan.files_to_download and not plan.disk_ok:
        return "insufficient_disk_space"
    if plan.exceeds_limit:
        return "confirmation_required"
    return None
