from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections.abc import Sequence
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path

from cmipget.core.filesystem import file_lock
from cmipget.models import (
    CloudStoreRecord,
    DownloadPlan,
    DownloadReport,
    FileDownloadResult,
    PlannedFile,
)
from cmipget.validation.checksum import compute_sha256

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CMIP_FN_RE = re.compile(
    r"^([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_"
    r"(r\d+i\d+(?:[a-z]+)?p\d+f\d+)_([A-Za-z0-9-]+)(?:_[^.]+)?\.nc$"
)


def _manifest_lock(output_dir: Path) -> AbstractContextManager[None]:
    """Serialize read-modify-write updates to manifest.json in output_dir."""
    return file_lock(output_dir / ".cmipget.lock")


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
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(tmp_path, manifest_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return manifest_path


def _load_manifest_entries(
    manifest_path: Path, *, strict: bool = False
) -> dict[str, dict[str, object]]:
    entries: dict[str, dict[str, object]] = {}
    if manifest_path.is_file():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(old, dict) and isinstance(old.get("files"), dict):
                if strict and any(not isinstance(v, dict) for v in old["files"].values()):
                    raise ValueError("Cannot adopt over invalid manifest entries")
                entries.update(old["files"])
                return entries
        except (OSError, json.JSONDecodeError, AttributeError):
            pass
        if strict:
            raise ValueError("Cannot adopt over an unreadable manifest")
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


def _adopt_entry(entry, previous, pf, path, listed):
    """Treat existing metadata as evidence, never re-baseline changed files."""
    if previous:
        trusted = previous.get("sha256")
        size = previous.get("size_bytes")
        if size is not None and size != path.stat().st_size:
            raise ValueError(f"Size conflicts with manifest: {path}")
        if trusted:
            digest = str(trusted).lower()
            # Adoption already verified listed hashes or computed local ones.
            actual = entry["sha256"] or compute_sha256(path)
            if str(actual).lower() != digest:
                raise ValueError(f"SHA-256 conflicts with manifest: {path}")
        entry.update({k: v for k, v in previous.items() if v is not None})
        for key in (
            "dataset_id",
            "dataset_version",
            "project",
            "source_id",
            "experiment_id",
            "variable_id",
            "member",
            "grid",
            "pid",
            "tracking_id",
            "discovery_node",
            "sha256",
        ):
            if previous.get(key) is not None:
                setattr(pf, key, previous[key])
    if entry["sha256"] and not (previous and previous.get("sha256")):
        entry["checksum_origin"] = "url_list" if listed else "local"


def write_manifest(
    output_dir: Path,
    plan: DownloadPlan,
    report: DownloadReport | Sequence[FileDownloadResult],
    plan_by_dest: dict[str, PlannedFile] | None = None,
    *,
    adopted_digests: set[str] | None = None,
) -> Path:
    """Persist or incrementally merge manifest.json in output_dir under directory lock."""
    root = output_dir.resolve()
    manifest_path = root / "manifest.json"
    items = report.results if isinstance(report, DownloadReport) else report
    with _manifest_lock(root):
        entries = _load_manifest_entries(manifest_path, strict=adopted_digests is not None)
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
                for field in (
                    "recorded_at",
                    "url_used",
                    "source",
                    "discovery_node",
                    "checksum_origin",
                ):
                    entry[field] = previous.get(field)
                if previous.get("readability") == "unavailable":
                    entry["readability"] = "unavailable"
            if res.readability is not None:
                entry["readability"] = res.readability
            if adopted_digests is not None and pf:
                _adopt_entry(
                    entry, previous, pf, Path(res.dest_path), pf.dest_path in adopted_digests
                )
            entries[mkey] = entry

        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "output_dir": str(root),
            "files": entries,
        }
        return _atomic_write_manifest(root, payload)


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
            "checksum_origin": "local",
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
