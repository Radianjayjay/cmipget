"""Approved job submission and portable transfer settings."""
from __future__ import annotations

import json
from pathlib import Path

from cmipget.core.storage import _atomic_write_json, default_jobs_dir
from cmipget.jobs.manager import start_job
from cmipget.models import DownloadConfig
from cmipget.planning.approval import freeze, saved, validate

__all__ = [
    "ApprovalRequired", "freeze", "run_saved", "save_settings",
    "saved", "settings", "transfer_settings", "validate",
]
_EXCLUDED = {"validate_cmd", "proxy", "verify_checksum"}
class ApprovalRequired(ValueError):
    """The plan exists but has not been approved on this host."""
def run_saved(key: str, config: DownloadConfig | None = None):
    plan, approved = saved(key)
    if not approved:
        raise ApprovalRequired("approval_required")
    validate(plan)
    cfg = (config or settings()).model_copy(
        update={"verify_checksum": True, "fallback_node_lookup": False, "solr_fallback": False}
    )
    return start_job(plan, cfg, approved_id=key)
def settings(path: Path | None = None) -> DownloadConfig:
    target = path or default_jobs_dir() / ".settings.json"
    base = DownloadConfig(segmented=True, recovery_rounds=5)
    if path is None and not target.exists():
        return base
    vals = json.loads(target.read_text(encoding="utf8"))
    if not isinstance(vals, dict) or not set(vals) <= set(DownloadConfig.model_fields) - _EXCLUDED:
        raise ValueError("Unknown or unsafe transfer settings")
    return DownloadConfig.model_validate({**base.model_dump(), **vals}, strict=True)
def save_settings(config: DownloadConfig):
    body = config.model_dump_json(indent=2, exclude=_EXCLUDED)
    _atomic_write_json(default_jobs_dir() / ".settings.json", body, mode=0o600)
    return json.loads(body)
def transfer_settings(action: str, path: Path):
    if action == "import":
        return save_settings(settings(path))
    if action != "export":
        raise ValueError("Expected import or export")
    body = settings().model_dump_json(indent=2, exclude=_EXCLUDED)
    with path.open("x", encoding="utf8") as fh:
        fh.write(body)
    return json.loads(body)
