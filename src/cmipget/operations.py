"""Approved job submission and portable transfer settings."""

from __future__ import annotations

import json
from pathlib import Path

from cmipget.core.storage import _atomic_write_json, default_jobs_dir
from cmipget.jobs.manager import start_job
from cmipget.models import DownloadConfig
from cmipget.planning.approval import freeze as freeze
from cmipget.planning.approval import saved as saved
from cmipget.planning.approval import validate as validate


class ApprovalRequired(ValueError):
    """The plan exists but has not been approved on this host."""


def run_saved(key: str, config: DownloadConfig | None = None):
    plan, approved = saved(key)
    if not approved:
        raise ApprovalRequired("approval_required")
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
