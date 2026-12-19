"""Immutable local plans and portable transfer settings."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from cmipget.jobs import _atomic_write_json, default_jobs_dir, start_job
from cmipget.models import DownloadConfig, DownloadPlan
from cmipget.planner import _assert_no_symlink_components, _free_disk_bytes, _transfer_limits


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
    ok, _ = _transfer_limits(
        _free_disk_bytes(root),
        plan.bytes_to_download,
        None,
        any(f.size_bytes is None and f.status == "download" for f in plan.files),
    )
    if not ok:
        raise ValueError("insufficient_disk_space")


def run_saved(key: str, config: DownloadConfig | None = None):
    plan, approved = saved(key)
    if not approved:
        raise ValueError("approval_required")
    validate(plan)
    cfg = config or settings()
    cfg = cfg.model_copy(
        update=dict(verify_checksum=True, fallback_node_lookup=False, solr_fallback=False)
    )
    return start_job(plan, cfg, approved_id=key)


def settings(path: Path | None = None) -> DownloadConfig:
    if path is None:
        path = default_jobs_dir() / ".settings.json"
        if not path.exists():
            return DownloadConfig(segmented=True, recovery_rounds=5)
    values = json.loads(path.read_text(encoding="utf8"))
    allowed = set(DownloadConfig.model_fields) - {"validate_cmd", "proxy", "verify_checksum"}
    if not isinstance(values, dict) or not set(values) <= allowed:
        raise ValueError("Unknown or unsafe transfer settings")
    defaults = DownloadConfig(segmented=True, recovery_rounds=5).model_dump()
    return DownloadConfig.model_validate({**defaults, **values}, strict=True)


def save_settings(config: DownloadConfig):
    body = config.model_dump_json(indent=2, exclude={"validate_cmd", "proxy", "verify_checksum"})
    _atomic_write_json(default_jobs_dir() / ".settings.json", body, mode=0o600)
    return json.loads(body)


def transfer_settings(action: str, path: Path):
    if action == "import":
        return save_settings(settings(path))
    config = settings()
    body = config.model_dump_json(indent=2, exclude={"validate_cmd", "proxy", "verify_checksum"})
    if action == "export":
        with path.open("x", encoding="utf8") as stream:
            stream.write(body)
    else:
        raise ValueError("Expected import or export")
    return json.loads(body)
