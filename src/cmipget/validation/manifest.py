from __future__ import annotations

import json
import re
import threading
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from cmipget import models as m
from cmipget.core.filesystem import file_lock, stat_identity
from cmipget.core.storage import _atomic_write_json
from cmipget.validation.checksum import compute_sha256

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CMIP_FN_RE = re.compile(
    r"^([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_"
    r"(r\d+i\d+(?:[a-z]+)?p\d+f\d+)_([A-Za-z0-9-]+)(?:_[^.]+)?\.nc$"
)
_CMIP7_FN_RE = re.compile(
    r"^([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_"
    r"([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_([A-Za-z0-9-]+)_"
    r"(r\d+i\d+(?:[a-z]+)?p\d+f\d+)(?:_[^.]+)?\.nc$"
)
_PF_FIELDS = (
    "dataset_id", "pid", "dataset_version", "member", "grid", "tracking_id",
    "discovery_node", "project", "source_id", "experiment_id", "variable_id",
)
_SKIP_KEEP = ("recorded_at", "url_used", "source", "discovery_node", "checksum_origin")
_CACHE_LOCK = threading.Lock()
_Entries = dict[str, dict[str, object]]
_MANIFEST_CACHE: dict[Path, tuple[tuple[int, ...], _Entries]] = {}
def _manifest_key(root: Path, dest_str: str) -> str:
    p = Path(dest_str).resolve()
    return p.relative_to(root).as_posix() if p.is_relative_to(root) else str(p)
def _stat_key(mp: Path):
    return stat_identity(mp)
def _cache_put(mp: Path, entries: _Entries, key=None) -> None:
    snap = {k: dict(v) for k, v in entries.items()}
    stamp = key or _stat_key(mp)
    with _CACHE_LOCK:
        # An atomic write changes the inode. Retain one generation per path.
        if len(_MANIFEST_CACHE) >= 64 and mp not in _MANIFEST_CACHE:
            del _MANIFEST_CACHE[next(iter(_MANIFEST_CACHE))]
        _MANIFEST_CACHE[mp] = (stamp, snap)
def load_manifest(target: str | Path) -> tuple[Path, dict[str, dict[str, object]]]:
    p = Path(target).expanduser().resolve()
    mp = p / "manifest.json" if p.is_dir() else p
    if not mp.is_file():
        raise FileNotFoundError(f"Manifest not found: {mp}")
    data = json.loads(mp.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(files := data.get("files"), dict):
        raise ValueError(f"Invalid manifest 'files' map: {mp}")
    if any(not isinstance(v, dict) for v in files.values()):
        raise ValueError(f"Invalid manifest entry in {mp}")
    return mp, files
def _load_entries(mp: Path, *, strict: bool = False) -> dict[str, dict[str, object]]:
    if not mp.is_file():
        return {}
    key = _stat_key(mp)
    with _CACHE_LOCK:
        cached = _MANIFEST_CACHE.get(mp)
    if cached and cached[0] == key:
        return {k: dict(v) for k, v in cached[1].items()}
    try:
        _, files = load_manifest(mp)
        _cache_put(mp, files, key)
        return dict(files)
    except (OSError, ValueError) as exc:
        if strict:
            raise ValueError("Cannot adopt over an unreadable or invalid manifest") from exc
        with suppress(OSError):
            mp.replace(mp.with_name(f"manifest.json.corrupt.{int(time.time())}"))
        return {}
def _update_manifest(root: Path, apply, *, strict: bool = False) -> Path:
    mp = root / "manifest.json"
    with file_lock(root / ".cmipget.lock"):
        entries = _load_entries(mp, strict=strict)
        apply(entries)
        now = datetime.now(timezone.utc).isoformat()
        body = json.dumps(
            dict(version=1, updated_at=now, output_dir=str(root), files=entries),
            separators=(",", ":"),
        )
        _atomic_write_json(mp, body)
        _cache_put(mp, entries)
        return mp
def write_manifest(
    output_dir: Path, plan: m.DownloadPlan, report,
    plan_by_dest: dict[str, m.PlannedFile] | None = None,
    *, adopted_digests: set[str] | None = None,
) -> Path:
    root = output_dir.resolve()
    items = report.results if isinstance(report, m.DownloadReport) else report
    by_dest = plan_by_dest if plan_by_dest is not None else {f.dest_path: f for f in plan.files}
    now = datetime.now(timezone.utc).isoformat()
    def apply(entries: dict[str, dict[str, object]]) -> None:
        for res in items:
            if res.status not in ("downloaded", "skipped"):
                continue
            pf = by_dest.get(res.planned_dest_path or res.dest_path)
            sha = res.sha256 if res.sha256 is not None else (pf.sha256 if pf else None)
            mkey = _manifest_key(root, res.dest_path)
            legacy = str((root / mkey).resolve())
            prev = entries.get(mkey) or (entries.pop(legacy, None) if mkey != legacy else None)
            entry: dict[str, object] = dict(
                filename=res.filename, dest_path=mkey, size_bytes=res.size_bytes, sha256=sha,
                recorded_at=now if res.status == "downloaded" else None, source=res.source,
                url_used=res.url_used, status=res.status,
                **{k: getattr(pf, k) if pf else None for k in _PF_FIELDS},
            )
            if res.status == "skipped" and sha and prev and prev.get("sha256") == sha:
                entry.update({k: prev.get(k) for k in _SKIP_KEEP})
                if prev.get("readability") == "unavailable":
                    entry["readability"] = "unavailable"
            if res.readability is not None:
                entry["readability"] = res.readability
            if adopted_digests is not None and pf:
                path = Path(res.dest_path)
                if prev:
                    if (sz := prev.get("size_bytes")) is not None and sz != path.stat().st_size:
                        raise ValueError(f"Size conflicts with manifest: {path}")
                    tr = prev.get("sha256")
                    actual = str(entry["sha256"] or compute_sha256(path)).lower() if tr else ""
                    if tr and actual != str(tr).lower():
                        raise ValueError(f"SHA-256 conflicts with manifest: {path}")
                    entry.update({k: v for k, v in prev.items() if v is not None})
                    for key in (*_PF_FIELDS, "sha256"):
                        if (val := prev.get(key)) is not None:
                            setattr(pf, key, val)
                if entry["sha256"] and not (prev and prev.get("sha256")):
                    orig = "url_list" if pf.dest_path in adopted_digests else "local"
                    entry["checksum_origin"] = orig
            entries[mkey] = entry
    return _update_manifest(root, apply, strict=adopted_digests is not None)
def write_cloud_manifest_entry(
    output_dir: Path, *, store: m.CloudStoreRecord, dest: Path,
    size_bytes: int, sha256: str, source: str, note: str,
) -> Path:
    root, dest_res = output_dir.expanduser().resolve(), dest.resolve()
    if not dest_res.is_relative_to(root):
        raise ValueError(f"Cloud manifest path escapes output_dir: {dest}")
    mkey = _manifest_key(root, str(dest_res))
    rec: dict[str, object] = dict(
        filename=dest_res.name, dest_path=mkey, dataset_id=store.zstore, project=store.project,
        source_id=store.source_id, experiment_id=store.experiment_id, variable_id=store.variable_id,
        member=store.member_id, grid=store.grid_label, dataset_version=store.version,
        recorded_at=datetime.now(timezone.utc).isoformat(),
        size_bytes=size_bytes, sha256=sha256, checksum_origin="local", tracking_id=None,
        source=source, zstore=store.zstore, note=note, url_used=store.https_url,
        status="downloaded",
    )
    return _update_manifest(root, lambda e: (e.pop(str(dest_res), None), e.update({mkey: rec})))
