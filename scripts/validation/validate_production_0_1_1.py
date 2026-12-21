#!/usr/bin/env python3
"""Reusable acceptance checks for cmipget 0.1.1 against a production CMIP6 archive.

This script is read-only towards the production archive. All state, logs, private
manifests, and temporary fixtures live under the explicit private ``--run-dir``.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from cmipget.discovery.stac import ESGFStacClient
from cmipget.jobs.journal import Journal
from cmipget.jobs.recovery import diagnose, repair_plan
from cmipget.models import (
    DatasetRecord,
    DownloadConfig,
    DownloadPlan,
    FileAsset,
    FileDownloadResult,
    PlannedFile,
    Query,
    SearchResult,
)
from cmipget.output.postprocess import make_command_validator, validate_netcdf_file
from cmipget.planning.planner import build_plan
from cmipget.transfer.errors import InsufficientDiskSpaceError
from cmipget.transfer.mirrors import load_local_roots
from cmipget.transfer.scheduler import download_plan
from cmipget.validation.manifest import write_manifest
from cmipget.validation.science import scientific_audit
from cmipget.validation.verify import verify_manifest


def _ISO() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _update_status(run_dir: Path, mutate) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    lock_path = run_dir / ".status.lock"
    with lock_path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            status_path = run_dir / "status.json"
            data: dict[str, Any]
            if status_path.is_file():
                try:
                    data = json.loads(status_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    data = {}
            else:
                data = {"created_at": _ISO(), "phases": {}}
            data.setdefault("phases", {})
            data.setdefault("created_at", _ISO())
            mutate(data)
            data["updated_at"] = _ISO()
            _atomic_json(status_path, data)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _set_phase(run_dir: Path, phase: str, **fields: object) -> None:
    def mutate(data: dict[str, Any]) -> None:
        entry = data["phases"].setdefault(phase, {})
        if fields.get("status") in ("running", "done"):
            entry.pop("error", None)
            entry.pop("failed_at", None)
        entry.update(fields)
        entry["updated_at"] = _ISO()

    _update_status(run_dir, mutate)


def _touch_phase(run_dir: Path, phase: str, **fields: object) -> None:
    def mutate(data: dict[str, Any]) -> None:
        entry = data["phases"].setdefault(phase, {})
        entry.update(fields)
        entry["updated_at"] = _ISO()

    _update_status(run_dir, mutate)


class PhaseLogger:
    def __init__(self, run_dir: Path, name: str) -> None:
        log_dir = run_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        self.path = log_dir / f"{name}.log"
        self._fh = self.path.open("a", encoding="utf-8", buffering=1)

    def log(self, message: str, *, level: str = "INFO") -> None:
        line = f"{_ISO()} {level} {message}"
        print(line, flush=True)
        self._fh.write(line + "\n")
        self._fh.flush()

    def close(self) -> None:
        self._fh.close()


def _sha256_file(path: Path, chunk_size: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Phase 1: production archive baseline, takeover, SHA-256, readability, science
# ---------------------------------------------------------------------------


def _compare_production_manifest(
    path: Path, expected_by_rel: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    if not path.is_file():
        return {"present": False}
    raw = path.read_bytes()
    info: dict[str, Any] = {
        "present": True,
        "path": str(path),
        "size_bytes": len(raw),
        "mtime": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
        "sha256": _sha256_bytes(raw),
    }
    try:
        data = json.loads(raw)
        files = data.get("files", {})
        info["files_count"] = len(files)
        matched = mismatched_sha = mismatched_size = unknown = 0
        names_unknown: list[str] = []
        for key, meta in files.items():
            if not isinstance(meta, dict):
                unknown += 1
                continue
            rel = meta.get("dest_path") or key
            exp = expected_by_rel.get(str(rel))
            if exp is None:
                unknown += 1
                if len(names_unknown) < 5:
                    names_unknown.append(str(rel))
                continue
            matched += 1
            if meta.get("sha256") and str(meta["sha256"]).lower() != exp["checksum"].lower():
                mismatched_sha += 1
            if meta.get("size_bytes") is not None and int(meta["size_bytes"]) != exp["size_bytes"]:
                mismatched_size += 1
        info.update(
            matched_authoritative=matched,
            mismatched_sha256=mismatched_sha,
            mismatched_size=mismatched_size,
            entries_not_in_authoritative=unknown,
            unknown_examples=names_unknown,
            subset_of_authoritative=matched == len(files) and unknown == 0,
        )
    except Exception as exc:  # noqa: BLE001
        info["parse_error"] = f"{type(exc).__name__}: {exc}"
    return info


def _load_state(path: Path, entries: list[dict[str, Any]]) -> dict[str, Any]:
    if not path.is_file():
        return {"present": False}
    raw = path.read_bytes()
    info: dict[str, Any] = {
        "present": True,
        "path": str(path),
        "size_bytes": len(raw),
        "sha256": _sha256_bytes(raw),
    }
    try:
        state = json.loads(raw)
        by_id = {e.get("file_id"): e for e in entries}
        status_counts: dict[str, int] = {}
        missing_ids = []
        byte_mismatch = 0
        note_mismatch = 0
        for fid, item in state.items():
            if not isinstance(item, dict):
                continue
            st = str(item.get("status"))
            status_counts[st] = status_counts.get(st, 0) + 1
            exp = by_id.get(fid)
            if exp is None:
                missing_ids.append(fid)
                continue
            if item.get("bytes") is not None and int(item["bytes"]) != exp["size_bytes"]:
                byte_mismatch += 1
            note = str(item.get("checksum_note") or "")
            if " vs " in note:
                left, right = note.split(" vs ", 1)
                if left.strip().lower() != right.strip().lower():
                    note_mismatch += 1
        info.update(
            entries=len(state),
            status_counts=status_counts,
            ids_not_in_authoritative=len(missing_ids),
            byte_mismatches=byte_mismatch,
            checksum_note_mismatches=note_mismatch,
        )
    except Exception as exc:  # noqa: BLE001
        info["parse_error"] = f"{type(exc).__name__}: {exc}"
    return info


def _summarize_logs(log_dir: Path) -> dict[str, Any]:
    if not log_dir.is_dir():
        return {"present": False}
    rows = []
    finished_line = None
    for p in sorted(log_dir.iterdir()):
        if not p.is_file():
            continue
        st = p.stat()
        rows.append(
            {
                "name": p.name,
                "size_bytes": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
            }
        )
        if p.name.startswith("cmipget-repair"):
            tail = p.read_bytes()[-65536:].decode("utf-8", "replace")
            for line in reversed(tail.splitlines()):
                if "FINISHED" in line:
                    finished_line = {"file": p.name, "line": line.strip()[-500:]}
                    break
    return {
        "present": True,
        "files": rows,
        "latest_finished_line": finished_line,
        "note": "Production logs were only stat'ed and tails read; nothing was modified.",
    }


def _build_adopted_manifest(
    incoming: Path,
    entries: list[dict[str, Any]],
    adopted_dir: Path,
    logger: PhaseLogger,
) -> dict[str, Any]:
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for e in entries:
        key = (
            str(e.get("source_id")),
            str(e.get("experiment_id")),
            str(e.get("variant_label")),
            str(e.get("grid_label")),
            str(e.get("version")),
        )
        groups.setdefault(key, []).append(e)
    datasets: list[DatasetRecord] = []
    for (source, exp, variant, grid, version), rows in groups.items():
        assets: list[FileAsset] = []
        for e in rows:
            fallback = [u for u in (e.get("fallback_urls") or []) if isinstance(u, str)]
            asset = FileAsset(
                filename=str(e["filename"]),
                href=str(e.get("primary_url") or fallback[0]),
                alternate_urls=fallback,
                size_bytes=int(e["size_bytes"]),
                sha256=str(e["checksum"]),
                local_path=str(e["local_path"]),
                node=e.get("data_node"),
                source="stac",
            )
            assets.append(asset)
        datasets.append(
            DatasetRecord(
                id=str(rows[0].get("dataset_id") or rows[0]["file_id"]),
                project="cmip6",
                source_id=source,
                experiment_id=exp,
                variable_id="tos",
                table_id="Oday",
                frequency="day",
                variant_label=variant,
                grid_label=grid,
                version=version,
                files=assets,
            )
        )
    q = Query(
        project="cmip6",
        source_id=sorted({str(e["source_id"]) for e in entries}),
        experiment_id=sorted({str(e["experiment_id"]) for e in entries}),
        variable_id=["tos"],
        table_id=["Oday"],
        frequency=["day"],
        latest=True,
        limit=max(1, min(5000, len(datasets))),
    )
    sr = SearchResult(
        query=q,
        total_matched=len(datasets),
        returned=len(datasets),
        datasets=datasets,
    )
    plan = build_plan(
        q,
        sr,
        adopted_dir,
        layout="compact",
        verify_existing=False,
        local_roots=load_local_roots([str(incoming)]),
    )
    adopted_dir.mkdir(parents=True, exist_ok=True)
    results: list[FileDownloadResult] = []
    for pf in plan.files:
        if pf.status not in ("skip_verified", "skip_local"):
            continue
        src = Path(pf.local_source_path or pf.dest_path)
        results.append(
            FileDownloadResult(
                filename=pf.filename,
                dest_path=str(src),
                planned_dest_path=pf.dest_path,
                status="skipped",
                bytes_downloaded=0,
                size_bytes=pf.size_bytes,
                sha256=pf.sha256,
                sha256_verified=bool(pf.sha256),
                source=pf.source,
                url_used=src.as_uri(),
            )
        )
    manifest_path = write_manifest(adopted_dir, plan, results)
    verify = verify_manifest(
        manifest_path,
        local_roots=[str(incoming)],
        size_only=True,
    )
    status_counts: dict[str, int] = {}
    for r in verify.results:
        status_counts[r.status] = status_counts.get(r.status, 0) + 1
    summary = {
        "adopted_manifest": str(manifest_path),
        "total_files": plan.total_files,
        "files_to_download": plan.files_to_download,
        "files_reused_local": plan.files_reused_local,
        "files_skipped": plan.files_skipped,
        "total_bytes": plan.total_bytes,
        "bytes_to_download": plan.bytes_to_download,
        "notices": plan.notices,
        "size_only_verify": {
            "total": verify.total,
            "ok": verify.ok,
            "failed": verify.failed,
            "statuses": status_counts,
        },
        "download_required_examples": [
            {"filename": pf.filename, "status": pf.status, "urls": pf.urls[:1]}
            for pf in plan.files
            if pf.status == "download"
        ][:10],
    }
    logger.log(
        "Adopted production files into private manifest: "
        f"total={plan.total_files} reused={plan.files_reused_local} "
        f"download_required={plan.files_to_download}"
    )
    return summary


def phase1(run_dir: Path, incoming: Path) -> int:
    run_dir = run_dir.expanduser().resolve()
    incoming = incoming.expanduser().resolve()
    if run_dir.is_relative_to(incoming):
        raise ValueError("Private run directory must not be inside the production archive")
    if not incoming.is_dir():
        raise FileNotFoundError(f"Production archive not found: {incoming}")
    phase_dir = run_dir / "phase1"
    adopted_dir = phase_dir / "adopted"
    phase_dir.mkdir(parents=True, exist_ok=True)
    log = PhaseLogger(run_dir, "phase1")

    lock = (run_dir / "phase1.lock").open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.log("Another phase1 process already holds the run lock; exiting.", level="ERROR")
        lock.close()
        return 2

    try:
        try:
            prev_nice = os.nice(0)
            os.nice(19)
        except OSError:
            prev_nice = None
        run_meta = {
            "started_at": _ISO(),
            "pid": os.getpid(),
            "python": sys.executable,
            "argv": sys.argv,
            "cwd": os.getcwd(),
            "run_dir": str(run_dir),
            "incoming": str(incoming),
            "nice_before": prev_nice,
            "read_only_production": True,
        }
        if not (run_dir / "run_meta.json").exists():
            _atomic_json(run_dir / "run_meta.json", run_meta)
        _set_phase(
            run_dir,
            "phase1",
            status="running",
            stage="baseline",
            pid=os.getpid(),
            started_at=run_meta["started_at"],
            private_run_dir=str(run_dir),
            incoming=str(incoming),
        )
        log.log(f"Phase 1 start: incoming={incoming} run_dir={run_dir}")

        fm_path = incoming / "manifests" / "file_manifest.json"
        if not fm_path.is_file():
            raise FileNotFoundError(f"Authoritative manifest not found: {fm_path}")
        fm_raw = fm_path.read_bytes()
        fm_sha = _sha256_bytes(fm_raw)
        entries = json.loads(fm_raw)
        if not isinstance(entries, list) or not entries:
            raise ValueError("Expected a non-empty file_manifest.json list")

        expected_by_rel: dict[str, dict[str, Any]] = {}
        duplicate_paths: list[str] = []
        invalid_checksum_entries = 0
        checksum_types: dict[str, int] = {}
        for e in entries:
            if not isinstance(e, dict) or "local_path" not in e or "checksum" not in e:
                invalid_checksum_entries += 1
                continue
            rel = str(e["local_path"])
            if rel in expected_by_rel:
                duplicate_paths.append(rel)
            expected_by_rel[rel] = e
            ctype = str(e.get("checksum_type") or "")
            checksum_types[ctype] = checksum_types.get(ctype, 0) + 1
            if not re.fullmatch(r"[0-9a-fA-F]{64}", str(e["checksum"])):
                invalid_checksum_entries += 1

        filenames = [str(e.get("filename")) for e in entries]
        unique_filenames = len(set(filenames))
        unique_checksums = len({str(e.get("checksum")).lower() for e in entries})
        pairs = sorted({(str(e.get("source_id")), str(e.get("experiment_id"))) for e in entries})
        models = sorted({str(e.get("source_id")) for e in entries})
        experiments = sorted({str(e.get("experiment_id")) for e in entries})
        variables = sorted({str(e.get("variable_id", "tos")) for e in entries})
        tables = sorted({str(e.get("table_id", "Oday")) for e in entries})
        total_bytes = sum(int(e["size_bytes"]) for e in entries if e.get("size_bytes") is not None)
        download_status: dict[str, int] = {}
        verify_status: dict[str, int] = {}
        selected_count = 0
        version_by_model: dict[str, set[str]] = {}
        for e in entries:
            ds = str(e.get("download_status"))
            download_status[ds] = download_status.get(ds, 0) + 1
            vs = str(e.get("verification_status"))
            verify_status[vs] = verify_status.get(vs, 0) + 1
            if e.get("selected"):
                selected_count += 1
            version_by_model.setdefault(str(e.get("source_id")), set()).add(str(e.get("version")))

        data_dir = incoming / "data"
        disk_files: dict[str, int] = {}
        residue: list[str] = []
        symlinks: list[str] = []
        for dirpath, _dirnames, fnames in os.walk(data_dir, followlinks=False):
            dp = Path(dirpath)
            for fn in fnames:
                full = dp / fn
                rel = full.relative_to(incoming).as_posix()
                if full.is_symlink():
                    symlinks.append(rel)
                if fn.endswith(".nc"):
                    try:
                        disk_files[rel] = int(full.stat().st_size)
                    except OSError:
                        disk_files[rel] = -1
                if fn.endswith((".part", ".seg")) or ".seg." in fn:
                    residue.append(rel)
        expected_paths = set(expected_by_rel)
        disk_paths = set(disk_files)
        missing = sorted(expected_paths - disk_paths)
        extra = sorted(disk_paths - expected_paths)
        size_mismatch = sorted(
            rel
            for rel in expected_paths & disk_paths
            if disk_files[rel] != int(expected_by_rel[rel]["size_bytes"])
        )

        hashes = {}
        for rel in (
            "manifest.json",
            "manifests/file_manifest.json",
            "manifests/discovery_result.json",
            "manifests/esgf_datasets_raw.json",
            "state/download_state.json",
            "scripts/run_cmipget.py",
            "reports/integrity_audit.json",
            "README.md",
        ):
            p = incoming / rel
            if p.is_file() and p.stat().st_size <= 64 * 1024 * 1024:
                hashes[rel] = {
                    "size_bytes": p.stat().st_size,
                    "sha256": _sha256_file(p),
                }

        production_manifest = _compare_production_manifest(
            incoming / "manifest.json", expected_by_rel
        )
        state_info = _load_state(incoming / "state" / "download_state.json", entries)
        logs_info = _summarize_logs(incoming / "logs")

        logger_sections = {
            "authoritative_manifest": {
                "path": str(fm_path),
                "sha256": fm_sha,
                "size_bytes": len(fm_raw),
                "mtime": datetime.fromtimestamp(fm_path.stat().st_mtime, timezone.utc).isoformat(),
                "entries": len(entries),
                "unique_filenames": unique_filenames,
                "unique_checksums": unique_checksums,
                "total_bytes": total_bytes,
                "total_bytes_gib": round(total_bytes / 1024**3, 6),
                "models": models,
                "model_count": len(models),
                "experiments": experiments,
                "experiment_count": len(experiments),
                "variables": variables,
                "tables": tables,
                "model_experiment_pairs": len(pairs),
                "duplicate_paths": duplicate_paths[:20],
                "invalid_checksum_entries": invalid_checksum_entries,
                "checksum_types": checksum_types,
                "download_status_counts": download_status,
                "verification_status_counts": verify_status,
                "selected_count": selected_count,
                "models_with_multiple_versions": {
                    m: sorted(v) for m, v in version_by_model.items() if len(v) > 1
                },
            },
            "own_metadata_scan": {
                "scope": str(data_dir),
                "scan_type": "metadata only (no content read during baseline)",
                "disk_nc_count": len(disk_files),
                "disk_total_bytes": sum(max(0, s) for s in disk_files.values()),
                "missing_vs_manifest": missing[:50],
                "missing_count": len(missing),
                "extra_nc": extra[:50],
                "extra_count": len(extra),
                "size_mismatch_count": len(size_mismatch),
                "size_mismatch_examples": size_mismatch[:20],
                "residue_count": len(residue),
                "residue_examples": residue[:20],
                "symlink_count": len(symlinks),
                "symlink_examples": symlinks[:20],
                "note": "Only data/ was metadata-scanned; archive/ contains historical backups.",
            },
            "manifest_cross_check": production_manifest,
            "state_cross_check": state_info,
            "logs_summary": logs_info,
            "file_hashes": hashes,
        }

        takeover = _build_adopted_manifest(incoming, entries, adopted_dir, log)
        logger_sections["takeover"] = takeover
        baseline_path = phase_dir / "baseline.json"
        _atomic_json(baseline_path, logger_sections)
        log.log(
            "Baseline written: "
            f"entries={len(entries)} disk_nc={len(disk_files)} "
            f"bytes={total_bytes} missing={len(missing)} extra={len(extra)} "
            f"size_mismatch={len(size_mismatch)} residue={len(residue)}"
        )
        log.log(
            "Cross-checks: production manifest.json="
            f"{production_manifest.get('files_count')} files "
            f"(subset={production_manifest.get('subset_of_authoritative')}); "
            f"state={state_info.get('status_counts')}"
        )

        checks_path = phase_dir / "checks.jsonl"
        records: dict[str, dict[str, Any]] = {}
        if checks_path.is_file():
            for line in checks_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("local_path"):
                    records[str(rec["local_path"])] = rec
        if records:
            log.log(f"Resuming Phase 1 from {len(records)} existing per-file records")

        total_files = len(expected_by_rel)
        done_bytes = sum(int(r.get("actual_size") or 0) for r in records.values())
        counters = {
            "completed": len(records),
            "sha_mismatch": sum(1 for r in records.values() if not r.get("sha_match")),
            "size_mismatch": sum(1 for r in records.values() if not r.get("size_match")),
            "readability_ok": sum(1 for r in records.values() if r.get("readability") == "ok"),
            "readability_corrupt": sum(
                1 for r in records.values() if r.get("readability") == "corrupt"
            ),
            "readability_unavailable": sum(
                1 for r in records.values() if r.get("readability") == "unavailable"
            ),
            "readability_error": sum(
                1 for r in records.values() if r.get("readability") == "error"
            ),
        }

        stop_heartbeat = threading.Event()

        def heartbeat() -> None:
            while not stop_heartbeat.wait(5.0):
                try:
                    _touch_phase(run_dir, "phase1", heartbeat_at=_ISO())
                except Exception:  # noqa: BLE001
                    pass

        hb = threading.Thread(target=heartbeat, name="phase1-heartbeat", daemon=True)
        hb.start()
        try:
            start_time = time.monotonic()
            start_done_bytes = done_bytes
            open_mode = "a" if checks_path.exists() else "w"
            with checks_path.open(open_mode, encoding="utf-8", buffering=1) as out:
                sorted_rels = sorted(expected_by_rel)
                for index, rel in enumerate(sorted_rels, start=1):
                    if rel in records:
                        continue
                    exp = expected_by_rel[rel]
                    path = incoming / rel
                    expected_sha = str(exp["checksum"]).lower()
                    expected_size = int(exp["size_bytes"])
                    _set_phase(
                        run_dir,
                        "phase1",
                        status="running",
                        stage="sha256_readability",
                        completed_files=counters["completed"],
                        total_files=total_files,
                        bytes_done=done_bytes,
                        total_bytes=total_bytes,
                        current_file=rel,
                        current_index=index,
                        sha_mismatches=counters["sha_mismatch"],
                        size_mismatches=counters["size_mismatch"],
                        readability_ok=counters["readability_ok"],
                        readability_corrupt=counters["readability_corrupt"],
                        readability_unavailable=counters["readability_unavailable"],
                    )
                    rec: dict[str, Any] = {
                        "local_path": rel,
                        "filename": exp.get("filename"),
                        "source_id": exp.get("source_id"),
                        "experiment_id": exp.get("experiment_id"),
                        "expected_size": expected_size,
                        "expected_sha256": expected_sha,
                        "original_checksum_source": "manifests/file_manifest.json",
                    }
                    try:
                        st = path.lstat()
                        rec["actual_size"] = int(st.st_size)
                        rec["mtime_ns"] = st.st_mtime_ns
                        rec["size_match"] = int(st.st_size) == expected_size
                        actual_sha = _sha256_file(path)
                        rec["actual_sha256"] = actual_sha
                        rec["sha_match"] = actual_sha == expected_sha
                        vres = validate_netcdf_file(path, "tos")
                        rec["readability"] = vres.status
                        rec["readability_detail"] = vres.detail
                    except FileNotFoundError:
                        rec.update(
                            actual_size=None,
                            actual_sha256=None,
                            size_match=False,
                            sha_match=False,
                            readability="missing",
                            readability_detail="File not found",
                        )
                    except Exception as exc:  # noqa: BLE001
                        rec.update(
                            readability="error",
                            readability_detail=f"{type(exc).__name__}: {exc}",
                        )
                    out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    out.flush()
                    records[rel] = rec
                    done_bytes += int(rec.get("actual_size") or 0)
                    counters["completed"] += 1
                    if not rec.get("sha_match"):
                        counters["sha_mismatch"] += 1
                    if not rec.get("size_match"):
                        counters["size_mismatch"] += 1
                    if rec.get("readability") == "ok":
                        counters["readability_ok"] += 1
                    elif rec.get("readability") == "corrupt":
                        counters["readability_corrupt"] += 1
                    elif rec.get("readability") == "unavailable":
                        counters["readability_unavailable"] += 1
                    elif rec.get("readability") == "error":
                        counters["readability_error"] += 1
                    if counters["completed"] % 25 == 0 or counters["completed"] == total_files:
                        elapsed = max(time.monotonic() - start_time, 1e-6)
                        rate = max(done_bytes - start_done_bytes, 0) / elapsed
                        remaining = max(total_bytes - done_bytes, 0)
                        eta = remaining / rate if rate > 0 else None
                        _set_phase(
                            run_dir,
                            "phase1",
                            completed_files=counters["completed"],
                            bytes_done=done_bytes,
                            rate_mib_s=round(rate / 1024**2, 3),
                            eta_seconds=round(eta, 1) if eta is not None else None,
                        )
                        log.log(
                            "progress "
                            f"{counters['completed']}/{total_files} "
                            f"bytes={done_bytes}/{total_bytes} "
                            f"rate={rate / 1024**2:.2f} MiB/s "
                            f"sha_mismatch={counters['sha_mismatch']}"
                        )
            _set_phase(
                run_dir,
                "phase1",
                stage="scientific_audit",
                current_file=None,
                completed_files=counters["completed"],
                bytes_done=done_bytes,
                heartbeat_at=_ISO(),
            )
            log.log("Per-file SHA-256/readability complete; running scientific_audit")
            science = scientific_audit(adopted_dir / "manifest.json", local_roots=[str(incoming)])
            science_path = phase_dir / "science_audit.json"
            _atomic_json(science_path, science)
        finally:
            stop_heartbeat.set()
            hb.join(timeout=10)

        sha_bad = [
            {
                "local_path": rel,
                "expected": r.get("expected_sha256"),
                "actual": r.get("actual_sha256"),
            }
            for rel, r in records.items()
            if not r.get("sha_match")
        ]
        size_bad = [
            {
                "local_path": rel,
                "expected": r.get("expected_size"),
                "actual": r.get("actual_size"),
            }
            for rel, r in records.items()
            if not r.get("size_match")
        ]
        readability_bad = [
            {
                "local_path": rel,
                "status": r.get("readability"),
                "detail": r.get("readability_detail"),
            }
            for rel, r in records.items()
            if r.get("readability") not in ("ok", "unavailable")
        ]
        readability_unavailable = [
            rel for rel, r in records.items() if r.get("readability") == "unavailable"
        ]
        fm_after_sha = _sha256_file(fm_path) if fm_path.is_file() else None
        science_rows = science.get("files") if isinstance(science, dict) else None
        issue_rows = []
        if isinstance(science_rows, list):
            for row in science_rows:
                if isinstance(row, dict) and row.get("issues"):
                    issue_rows.append(
                        {
                            "filename": row.get("filename"),
                            "issues": row.get("issues")[:10],
                        }
                    )
        science_summary = {
            "status": science.get("status") if isinstance(science, dict) else None,
            "detail": science.get("detail") if isinstance(science, dict) else None,
            "rows": len(science_rows) if isinstance(science_rows, list) else 0,
            "files_with_issues": len(issue_rows),
            "issue_examples": issue_rows[:20],
            "mixed_members_or_grids": len(science.get("mixed_members_or_grids", []))
            if isinstance(science, dict)
            else None,
            "missing_experiment_groups": len(science.get("missing_experiments", {}))
            if isinstance(science, dict)
            else None,
            "report_path": str(science_path),
        }
        all_ok = (
            len(records) == total_files
            and counters["sha_mismatch"] == 0
            and counters["size_mismatch"] == 0
            and counters["readability_corrupt"] == 0
            and counters["readability_error"] == 0
            and len(missing) == 0
            and len(extra) == 0
            and len(residue) == 0
            and len(symlinks) == 0
            and fm_after_sha == fm_sha
        )
        summary = {
            "finished_at": _ISO(),
            "status": "ok" if all_ok and science_summary["status"] == "ok" else "review",
            "checksums_and_sizes_ok": all_ok,
            "total_files": total_files,
            "records": len(records),
            "total_bytes_checked": sum(int(r.get("actual_size") or 0) for r in records.values()),
            "expected_total_bytes": total_bytes,
            "sha256_match_count": sum(1 for r in records.values() if r.get("sha_match")),
            "sha256_mismatch_count": len(sha_bad),
            "sha256_mismatch_examples": sha_bad[:20],
            "size_mismatch_count": len(size_bad),
            "size_mismatch_examples": size_bad[:20],
            "readability_counts": {
                "ok": counters["readability_ok"],
                "corrupt": counters["readability_corrupt"],
                "unavailable": counters["readability_unavailable"],
                "error": counters["readability_error"],
            },
            "readability_bad_examples": readability_bad[:20],
            "readability_unavailable_count": len(readability_unavailable),
            "readability_unavailable_examples": readability_unavailable[:10],
            "missing_count": len(missing),
            "extra_count": len(extra),
            "residue_count": len(residue),
            "symlink_count": len(symlinks),
            "authoritative_manifest_sha256_before": fm_sha,
            "authoritative_manifest_sha256_after": fm_after_sha,
            "production_manifest_unchanged": fm_after_sha == fm_sha,
            "scientific_audit": science_summary,
            "baseline_path": str(baseline_path),
            "checks_path": str(checks_path),
        }
        summary_path = phase_dir / "summary.json"
        _atomic_json(summary_path, summary)
        _set_phase(
            run_dir,
            "phase1",
            status="done" if summary["status"] in ("ok", "review") else "failed",
            stage="complete",
            finished_at=summary["finished_at"],
            summary_path=str(summary_path),
            completed_files=len(records),
            total_files=total_files,
            bytes_done=summary["total_bytes_checked"],
            total_bytes=total_bytes,
            sha_mismatch_count=summary["sha256_mismatch_count"],
            readability_corrupt=summary["readability_counts"]["corrupt"],
            readability_ok=summary["readability_counts"]["ok"],
            science_status=science_summary["status"],
            science_files_with_issues=science_summary["files_with_issues"],
            results_status=summary["status"],
            current_file=None,
        )
        log.log(
            f"Phase 1 complete: status={summary['status']} "
            f"sha_mismatch={summary['sha256_mismatch_count']} "
            f"readability={summary['readability_counts']} "
            f"science={science_summary['status']} issues={science_summary['files_with_issues']}"
        )
        return 0 if all_ok else 1
    except Exception as exc:  # noqa: BLE001
        log.log(f"Phase 1 failed: {type(exc).__name__}: {exc}", level="ERROR")
        _set_phase(
            run_dir,
            "phase1",
            status="failed",
            error=f"{type(exc).__name__}: {exc}",
            failed_at=_ISO(),
        )
        raise
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
        log.close()


# ---------------------------------------------------------------------------
# Phase 2: live ESGF metadata comparison and CMIP7 retrieval probe
# ---------------------------------------------------------------------------


def _baseline_models_experiments(incoming: Path) -> tuple[list[str], list[str]]:
    fm = json.loads((incoming / "manifests" / "file_manifest.json").read_text(encoding="utf-8"))
    models = sorted({str(e["source_id"]) for e in fm})
    experiments = sorted({str(e["experiment_id"]) for e in fm})
    return models, experiments


def _expected_from_manifest(incoming: Path) -> dict[str, dict[str, Any]]:
    fm = json.loads((incoming / "manifests" / "file_manifest.json").read_text(encoding="utf-8"))
    return {str(e["filename"]): e for e in fm}


def _summarize_search_result(
    sr: SearchResult,
    expected: dict[str, dict[str, Any]],
    duration_s: float,
) -> dict[str, Any]:
    files: dict[str, dict[str, Any]] = {}
    duplicate_file_rows = 0
    node_counts: dict[str, int] = {}
    for ds in sr.datasets:
        for asset in ds.files:
            fn = asset.filename
            urls = [u for u in [asset.href, *asset.alternate_urls] if u]
            hosts = []
            for u in urls:
                try:
                    p = urlparse(u)
                    hosts.append(p.hostname or "")
                except ValueError:
                    hosts.append("")
            host = str(asset.node or ds.discovery_node or (hosts[0] if hosts else ""))
            node_counts[host] = node_counts.get(host, 0) + 1
            row = {
                "filename": fn,
                "dataset_id": ds.id,
                "source_id": ds.source_id,
                "experiment_id": ds.experiment_id,
                "variant_label": ds.variant_label,
                "grid_label": ds.grid_label,
                "version": ds.version,
                "size_bytes": asset.size_bytes,
                "sha256": asset.sha256.lower() if asset.sha256 else None,
                "url_count": len(urls),
                "hosts": sorted(set(hosts)),
                "node": host,
                "urls": urls[:5],
            }
            if fn in files:
                duplicate_file_rows += 1
                existing = files[fn]
                merged_urls = list(dict.fromkeys([*existing["urls"], *urls]))
                existing["url_count"] = max(existing["url_count"], len(merged_urls))
                existing["urls"] = merged_urls[:5]
                existing["hosts"] = sorted(set(existing["hosts"]) | set(hosts))
            else:
                files[fn] = row
    expected_names = set(expected)
    returned_names = set(files)
    missing = sorted(expected_names - returned_names)
    extra = sorted(returned_names - expected_names)
    matched = expected_names & returned_names
    version_mismatch = []
    checksum_mismatch = []
    size_mismatch = []
    metadata_mismatch = []
    missing_checksum_count = 0
    for fn in sorted(matched):
        got = files[fn]
        exp = expected[fn]
        if str(got.get("version") or "").removeprefix("v") != str(
            exp.get("version") or ""
        ).removeprefix("v"):
            version_mismatch.append(
                {"filename": fn, "expected": exp.get("version"), "returned": got.get("version")}
            )
        if not got.get("sha256"):
            missing_checksum_count += 1
        elif got["sha256"] != str(exp.get("checksum") or "").lower():
            checksum_mismatch.append(
                {
                    "filename": fn,
                    "expected": exp.get("checksum"),
                    "returned": got.get("sha256"),
                }
            )
        if got.get("size_bytes") is not None and int(got["size_bytes"]) != int(
            exp.get("size_bytes")
        ):
            size_mismatch.append(
                {
                    "filename": fn,
                    "expected": exp.get("size_bytes"),
                    "returned": got.get("size_bytes"),
                }
            )
        for key, exp_key in (
            ("source_id", "source_id"),
            ("experiment_id", "experiment_id"),
            ("variant_label", "variant_label"),
            ("grid_label", "grid_label"),
        ):
            if got.get(key) and str(got[key]) != str(exp.get(exp_key)):
                metadata_mismatch.append(
                    {
                        "filename": fn,
                        "field": key,
                        "expected": exp.get(exp_key),
                        "returned": got.get(key),
                    }
                )
    url_count_distribution: dict[str, int] = {}
    for row in files.values():
        key = str(min(row["url_count"], 5))
        url_count_distribution[key] = url_count_distribution.get(key, 0) + 1
    return {
        "duration_seconds": round(duration_s, 3),
        "datasets_returned": len(sr.datasets),
        "total_matched_reported": sr.total_matched,
        "returned_reported": sr.returned,
        "files_returned_unique": len(files),
        "duplicate_file_rows": duplicate_file_rows,
        "discovery_nodes": sr.discovery_nodes,
        "notices": sr.notices,
        "warnings": [w.model_dump() for w in sr.warnings[:20]],
        "matched_expected": len(matched),
        "recall_vs_expected": round(len(matched) / len(expected_names), 6)
        if expected_names
        else 0.0,
        "missing_expected_count": len(missing),
        "missing_expected": missing,
        "extra_returned_count": len(extra),
        "extra_returned": extra[:100],
        "version_mismatch_count": len(version_mismatch),
        "version_mismatch_examples": version_mismatch[:20],
        "checksum_missing_count": missing_checksum_count,
        "checksum_mismatch_count": len(checksum_mismatch),
        "checksum_mismatch_examples": checksum_mismatch[:20],
        "size_mismatch_count": len(size_mismatch),
        "size_mismatch_examples": size_mismatch[:20],
        "metadata_mismatch_count": len(metadata_mismatch),
        "metadata_mismatch_examples": metadata_mismatch[:20],
        "url_count_distribution": url_count_distribution,
        "multi_url_files": sum(1 for r in files.values() if r["url_count"] >= 2),
        "node_distribution": dict(sorted(node_counts.items())),
        "files_map": files,
    }


async def _phase2_live(run_dir: Path, incoming: Path) -> int:
    phase_dir = run_dir / "phase2"
    phase_dir.mkdir(parents=True, exist_ok=True)
    log = PhaseLogger(run_dir, "phase2")
    try:
        models, experiments = _baseline_models_experiments(incoming)
        expected = _expected_from_manifest(incoming)
        _set_phase(
            run_dir,
            "phase2",
            status="running",
            started_at=_ISO(),
            pid=os.getpid(),
            stage="cmip6_modes",
            modes={},
        )
        log.log(
            f"Phase 2 start: expected_files={len(expected)} models={len(models)} "
            f"experiments={experiments}"
        )
        modes = [
            ("west", "west", False),
            ("east", "east", False),
            ("auto", "auto", False),
            ("joint_solr", "auto", True),
        ]
        summary: dict[str, Any] = {
            "started_at": _ISO(),
            "expected_files": len(expected),
            "models": models,
            "experiments": experiments,
            "modes": {},
        }
        for label, node, solr in modes:
            q = Query(
                project="cmip6",
                source_id=models,
                experiment_id=experiments,
                variable_id=["tos"],
                table_id=["Oday"],
                frequency=["day"],
                solr_search=solr,
                latest=True,
                limit=5000,
            )
            _touch_phase(run_dir, "phase2", current_mode=label)
            log.log(f"CMIP6 metadata query mode={label} node={node} solr={solr}")
            t0 = time.monotonic()
            try:
                async with ESGFStacClient(node=node, timeout=60.0) as client:
                    sr = await client.search(q)
                result = _summarize_search_result(sr, expected, time.monotonic() - t0)
                result["ok"] = True
            except Exception as exc:  # noqa: BLE001
                elapsed = round(time.monotonic() - t0, 3)
                result = {
                    "ok": False,
                    "duration_seconds": elapsed,
                    "error": f"{type(exc).__name__}: {exc}",
                    "matched_expected": 0,
                    "missing_expected_count": len(expected),
                    "files_map": {},
                }
                log.log(f"Mode {label} failed: {result['error']}", level="ERROR")
            mode_path = phase_dir / f"cmip6_{label}.json"
            _atomic_json(mode_path, result)
            compact = {
                k: v for k, v in result.items() if k not in ("files_map", "missing_expected")
            }
            compact["missing_expected_examples"] = result.get("missing_expected", [])[:20]
            compact["report_path"] = str(mode_path)
            summary["modes"][label] = compact
            _set_phase(
                run_dir,
                "phase2",
                current_mode=None,
                **{
                    f"mode_{label}": {
                        "ok": result.get("ok"),
                        "matched_expected": result.get("matched_expected"),
                        "missing_expected_count": result.get("missing_expected_count"),
                        "version_mismatch_count": result.get("version_mismatch_count"),
                        "error": result.get("error"),
                    }
                },
            )
            log.log(
                f"Mode {label}: ok={result.get('ok')} "
                f"datasets={result.get('datasets_returned')} "
                f"files={result.get('files_returned_unique')} "
                f"matched={result.get('matched_expected')}/{len(expected)} "
                f"missing={result.get('missing_expected_count')} "
                f"version_diff={result.get('version_mismatch_count')} "
                f"multi_url={result.get('multi_url_files')} "
                f"duration={result.get('duration_seconds')}s"
            )

        cmip7_queries = [
            (
                "tos_metadata",
                Query(project="cmip7", variable_id=["tos"], latest=True, limit=5),
            ),
            (
                "broad_metadata",
                Query(project="cmip7", latest=True, limit=5),
            ),
        ]
        cmip7_results: dict[str, Any] = {}
        _touch_phase(run_dir, "phase2", stage="cmip7_probe", current_mode="cmip7")
        for label, q in cmip7_queries:
            t0 = time.monotonic()
            try:
                async with ESGFStacClient(node="auto", timeout=60.0) as client:
                    sr = await client.search(q)
                rows = []
                for ds in sr.datasets[:5]:
                    rows.append(
                        {
                            "id": ds.id,
                            "source_id": ds.source_id,
                            "experiment_id": ds.experiment_id,
                            "variable_id": ds.variable_id,
                            "frequency": ds.frequency,
                            "variants": [ds.variant_label] if ds.variant_label else [],
                            "grid_labels": [ds.grid_label] if ds.grid_label else [],
                            "version": ds.version,
                            "files": [
                                {
                                    "filename": f.filename,
                                    "size_bytes": f.size_bytes,
                                    "sha256_present": bool(f.sha256),
                                    "asset_source": f.source,
                                    "url_count": 1 + len(f.alternate_urls),
                                }
                                for f in ds.files[:3]
                            ],
                        }
                    )
                cmip7_results[label] = {
                    "ok": True,
                    "duration_seconds": round(time.monotonic() - t0, 3),
                    "total_matched": sr.total_matched,
                    "returned": sr.returned,
                    "discovery_nodes": sr.discovery_nodes,
                    "notices": sr.notices,
                    "warnings": [w.model_dump() for w in sr.warnings[:10]],
                    "samples": rows,
                }
                log.log(
                    f"CMIP7 probe {label}: returned={sr.returned} "
                    f"total={sr.total_matched} nodes={sr.discovery_nodes}"
                )
            except Exception as exc:  # noqa: BLE001
                cmip7_results[label] = {
                    "ok": False,
                    "duration_seconds": round(time.monotonic() - t0, 3),
                    "error": f"{type(exc).__name__}: {exc}",
                }
                log.log(f"CMIP7 probe {label} failed: {exc}", level="ERROR")
        summary["cmip7_probe"] = cmip7_results
        summary["finished_at"] = _ISO()
        summary_path = phase_dir / "summary.json"
        _atomic_json(summary_path, summary)
        _set_phase(
            run_dir,
            "phase2",
            status="done",
            finished_at=summary["finished_at"],
            stage="complete",
            current_mode=None,
            summary_path=str(summary_path),
        )
        log.log(f"Phase 2 complete: {summary_path}")
        return 0
    except Exception as exc:  # noqa: BLE001
        log.log(f"Phase 2 failed: {type(exc).__name__}: {exc}", level="ERROR")
        _set_phase(
            run_dir,
            "phase2",
            status="failed",
            error=f"{type(exc).__name__}: {exc}",
            failed_at=_ISO(),
        )
        raise
    finally:
        log.close()


# ---------------------------------------------------------------------------
# Phase 4: isolated fault/recovery scenarios using mock servers and tiny copies
# ---------------------------------------------------------------------------


def _make_small_plan(
    out_dir: Path,
    filename: str,
    urls: list[str],
    *,
    size_bytes: int,
    sha256: str,
) -> DownloadPlan:
    root = out_dir.resolve()
    dest = root / filename
    q = Query(project="cmip6", limit=1)
    pf = PlannedFile(
        dataset_id="TEST.CMIP6.fixture",
        project="cmip6",
        source_id="TEST",
        experiment_id="historical",
        variable_id="tos",
        filename=filename,
        dest_path=str(dest),
        urls=urls,
        size_bytes=size_bytes,
        sha256=sha256,
        source="stac",
        status="download",
    )
    return DownloadPlan(
        query=q,
        output_dir=str(root),
        layout="flat",
        total_files=1,
        files_to_download=1,
        files_skipped=0,
        total_bytes=size_bytes,
        bytes_to_download=size_bytes,
        free_disk_bytes=shutil.disk_usage(root if root.exists() else root.parent).free,
        disk_ok=True,
        exceeds_limit=False,
        files=[pf],
    )


class MockHTTPServer:
    """Tiny loopback HTTP fixture supporting Range, errors, delays, tamper-once."""

    def __init__(self, routes: dict[str, dict[str, Any]] | None = None) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.routes: dict[str, dict[str, Any]] = dict(routes or {})
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._consumed_corrupt: set[str] = set()
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def do_HEAD(self) -> None:
                self._handle(head_only=True)

            def do_GET(self) -> None:
                self._handle(head_only=False)

            def _handle(self, *, head_only: bool) -> None:
                path = urlparse(self.path).path
                rng = self.headers.get("Range")
                with server_ref._lock:
                    server_ref.requests.append(
                        {
                            "method": "HEAD" if head_only else "GET",
                            "path": path,
                            "range": rng,
                            "if_range": self.headers.get("If-Range"),
                            "time": time.time(),
                        }
                    )
                cfg = server_ref.routes.get(path)
                if cfg is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if cfg.get("delay"):
                    time.sleep(float(cfg["delay"]))
                status = int(cfg.get("status", 200))
                if status != 200:
                    body = cfg.get("body") or b""
                    self.send_response(status)
                    for k, v in (cfg.get("headers") or {}).items():
                        self.send_header(k, str(v))
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if body and not head_only:
                        self.wfile.write(body)
                    return
                data = bytes(cfg["data"])
                if cfg.get("corrupt_once"):
                    with server_ref._lock:
                        if path not in server_ref._consumed_corrupt:
                            server_ref._consumed_corrupt.add(path)
                            data = b"X" * len(data)
                total = len(data)
                start, end = 0, total - 1
                use_range = bool(rng) and not cfg.get("ignore_range")
                if use_range and rng:
                    m = re.match(r"bytes=(\d+)-(\d*)$", rng)
                    if not m:
                        self.send_response(416)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else total - 1
                    if start >= total or end >= total or start > end:
                        self.send_response(416)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    body = data[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                else:
                    body = data
                    self.send_response(200)
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                if head_only:
                    return
                try:
                    chunk = int(cfg.get("chunk_size", 0)) or len(body)
                    delay = float(cfg.get("chunk_delay", 0.0))
                    if chunk <= 0:
                        chunk = max(len(body), 1)
                    for i in range(0, len(body), chunk):
                        self.wfile.write(body[i : i + chunk])
                        self.wfile.flush()
                        if delay:
                            time.sleep(delay)
                except OSError:
                    return

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._httpd = Server(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> MockHTTPServer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def requests_for(self, path: str) -> list[dict[str, Any]]:
        with self._lock:
            return [r for r in self.requests if r["path"] == path]

    def clear_requests(self) -> None:
        with self._lock:
            self.requests.clear()


def _phase4_config(**overrides: Any) -> DownloadConfig:
    defaults: dict[str, Any] = {
        "concurrency": 1,
        "max_retries": 0,
        "fallback_node_lookup": False,
        "solr_fallback": False,
        "persist_host_stats": False,
        "verify_checksum": True,
        "segmented": False,
        "min_speed_bps": 0,
        "stall_seconds": 30.0,
    }
    defaults.update(overrides)
    return DownloadConfig(**defaults)


def _child_interrupt(url: str, out_dir: Path, filename: str, sha: str, size: int) -> int:
    plan = _make_small_plan(out_dir, filename, [url], size_bytes=size, sha256=sha)
    report = asyncio.run(
        download_plan(
            plan,
            _phase4_config(read_timeout=30.0),
        )
    )
    print(json.dumps({"downloaded": report.downloaded, "failed": report.failed}))
    return 0


async def _phase4_scenarios(run_dir: Path, log: PhaseLogger) -> dict[str, Any]:
    phase_dir = run_dir / "phase4"
    phase_dir.mkdir(parents=True, exist_ok=True)
    scenarios: list[dict[str, Any]] = []
    work_root = phase_dir / "work"
    work_root.mkdir(parents=True, exist_ok=True)
    temp_ctx = tempfile.TemporaryDirectory(prefix="run-", dir=work_root)
    work = Path(temp_ctx.name)
    _set_phase(
        run_dir,
        "phase4",
        status="running",
        started_at=_ISO(),
        pid=os.getpid(),
        work_dir=str(work),
        scenarios=scenarios,
    )

    async def record(name: str, fn):
        log.log(f"Phase 4 scenario start: {name}")
        t0 = time.monotonic()
        try:
            evidence = await fn()
            row = {
                "name": name,
                "status": "passed",
                "duration_seconds": round(time.monotonic() - t0, 3),
                "evidence": evidence,
            }
            log.log(f"Phase 4 scenario passed: {name} {json.dumps(evidence)[:500]}")
        except Exception as exc:  # noqa: BLE001
            row = {
                "name": name,
                "status": "failed",
                "duration_seconds": round(time.monotonic() - t0, 3),
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": __import__("traceback").format_exc(),
            }
            log.log(
                f"Phase 4 scenario failed: {name}: {type(exc).__name__}: {exc}",
                level="ERROR",
            )
        scenarios.append(row)
        _set_phase(run_dir, "phase4", scenarios=scenarios)
        return row

    payload = (b"CMIP6-Oday-tos-validation-" + bytes(range(64))) * 2048
    payload_sha = _sha256_bytes(payload)
    fname = "tos_Oday_TEST_historical_r1i1p1f1_gn_20000101-20001231.nc"

    async def run_async_scenarios() -> None:
        # 1. Real child process interrupted mid-transfer, then Range resume.
        async def process_interrupt() -> dict[str, Any]:
            out = work / "process_interrupt"
            out.mkdir(parents=True, exist_ok=True)
            interrupt_data = payload * 10
            interrupt_sha = _sha256_bytes(interrupt_data)
            route = f"/slow/{fname}"
            slow_cfg = {
                route: {
                    "data": interrupt_data,
                    "chunk_size": 8192,
                    "chunk_delay": 0.02,
                }
            }
            with MockHTTPServer(slow_cfg) as srv:
                stderr_path = work / "child_interrupt.stderr.log"
                cmd = [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "child-interrupt",
                    "--url",
                    f"{srv.base_url}{route}",
                    "--out-dir",
                    str(out),
                    "--filename",
                    fname,
                    "--sha256",
                    interrupt_sha,
                    "--size",
                    str(len(interrupt_data)),
                ]
                with stderr_path.open("wb") as err:
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=err,
                        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                    )
                    partial_deadline = time.monotonic() + 10
                    partial_size = 0
                    while time.monotonic() < partial_deadline:
                        p = out / f"{fname}.part"
                        if p.is_file():
                            try:
                                partial_size = p.stat().st_size
                            except OSError:
                                partial_size = 0
                            if partial_size >= 16384:
                                break
                        if proc.poll() is not None:
                            break
                        await asyncio.sleep(0.02)
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=5)
                    if proc.returncode is None:
                        raise RuntimeError("Child process did not stop after kill")
                part = out / f"{fname}.part"
                if not part.is_file():
                    raise AssertionError(
                        f"Expected partial file after kill; stderr="
                        f"{stderr_path.read_text(errors='replace')[-1000:]}"
                    )
                partial_size = part.stat().st_size
                if not (0 < partial_size < len(interrupt_data)):
                    raise AssertionError(f"Unexpected partial size {partial_size}")
                try:
                    states_after_kill = diagnose(out).get("states")
                except Exception as exc:  # noqa: BLE001
                    states_after_kill = {
                        "diagnose_error": f"{type(exc).__name__}: {exc}",
                        "sqlite_files": sorted(x.name for x in out.glob("*.sqlite*")),
                    }
                srv.clear_requests()
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{srv.base_url}{route}"],
                    size_bytes=len(interrupt_data),
                    sha256=interrupt_sha,
                )
                rep = await download_plan(plan, _phase4_config(read_timeout=30.0))
                if rep.downloaded != 1 or rep.failed != 0:
                    raise AssertionError(f"Resume failed: {rep}")
                if (out / fname).read_bytes() != interrupt_data:
                    raise AssertionError("Resumed content mismatch")
                ranges = [r["range"] for r in srv.requests_for(route)]
                if not any(
                    rng and int(rng.split("=")[1].split("-")[0]) == partial_size for rng in ranges
                ):
                    raise AssertionError(f"No Range resume at {partial_size}; ranges={ranges}")
                try:
                    final_states = diagnose(out).get("states")
                except Exception as exc:  # noqa: BLE001
                    final_states = {"diagnose_error": f"{type(exc).__name__}: {exc}"}
                return {
                    "child_killed_signal": "SIGKILL",
                    "partial_size_after_kill": partial_size,
                    "journal_states_after_kill": states_after_kill,
                    "journal_states_after_resume": final_states,
                    "resume_range_headers": ranges,
                    "final_sha256_match": True,
                    "final_size": len(interrupt_data),
                }

        await record("process_interrupt_and_range_resume", process_interrupt)

        # 2. Network fault scenarios: 404, timeout, 429 failover.
        async def network_faults() -> dict[str, Any]:
            evidence: dict[str, Any] = {}
            route_404 = f"/missing/{fname}"
            route_to = f"/timeout/{fname}"
            route_429 = f"/429/{fname}"
            bad_routes = {
                route_404: {"status": 404},
                route_to: {"data": payload, "delay": 1.5},
                route_429: {
                    "status": 429,
                    "headers": {"Retry-After": "0.05"},
                },
            }
            good_routes = {
                route_404: {"data": payload},
                route_to: {"data": payload},
                route_429: {"data": payload},
            }
            with MockHTTPServer(bad_routes) as bad, MockHTTPServer(good_routes) as good:
                # 404: non-retryable, one request then alternate mirror.
                out = work / "fault_404"
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{bad.base_url}{route_404}", f"{good.base_url}{route_404}"],
                    size_bytes=len(payload),
                    sha256=payload_sha,
                )
                rep = await download_plan(plan, _phase4_config(max_retries=2))
                used = rep.results[0].url_used or ""
                if rep.downloaded != 1 or not used.startswith(good.base_url):
                    raise AssertionError(f"404 failover failed: {rep}")
                bad_hits = len(bad.requests_for(route_404))
                if bad_hits != 1:
                    raise AssertionError(f"404 should not retry, hits={bad_hits}")
                evidence["http_404"] = {
                    "bad_hits": bad_hits,
                    "used_good_mirror": True,
                    "final_exists": (out / fname).is_file(),
                }
                # Timeout: slow headers on bad mirror, alternate mirror succeeds.
                out = work / "fault_timeout"
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{bad.base_url}{route_to}", f"{good.base_url}{route_to}"],
                    size_bytes=len(payload),
                    sha256=payload_sha,
                )
                rep = await download_plan(
                    plan,
                    _phase4_config(max_retries=0, read_timeout=0.25, connect_timeout=0.5),
                )
                used = rep.results[0].url_used or ""
                if rep.downloaded != 1 or not used.startswith(good.base_url):
                    raise AssertionError(f"Timeout failover failed: {rep}")
                evidence["network_timeout"] = {
                    "read_timeout": 0.25,
                    "used_good_mirror": True,
                    "final_exists": (out / fname).is_file(),
                }
                # 429 with Retry-After and alternate host/port succeeds.
                out = work / "fault_429"
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{bad.base_url}{route_429}", f"{good.base_url}{route_429}"],
                    size_bytes=len(payload),
                    sha256=payload_sha,
                )
                rep = await download_plan(plan, _phase4_config(max_retries=0))
                used = rep.results[0].url_used or ""
                if rep.downloaded != 1 or not used.startswith(good.base_url):
                    raise AssertionError(f"429 failover failed: {rep}")
                evidence["http_429"] = {
                    "retry_after_header": "0.05s",
                    "used_good_mirror": True,
                    "final_exists": (out / fname).is_file(),
                }
            return evidence

        await record("network_404_timeout_429", network_faults)

        # 3. Merge cancellation keeps lease held until merge thread exits.
        async def merge_cancel() -> dict[str, Any]:
            import cmipget.transfer.segmented as dl

            out = work / "merge_cancel"
            route = f"/seg/{fname}"
            data = payload[:65536]
            sha = _sha256_bytes(data)
            with MockHTTPServer({route: {"data": data}}) as srv:
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{srv.base_url}{route}"],
                    size_bytes=len(data),
                    sha256=sha,
                )
                entered = threading.Event()
                release = threading.Event()
                original = dl._merge_and_hash_segments

                def paused(*args: Any):
                    entered.set()
                    if not release.wait(10):
                        raise RuntimeError("merge release timeout")
                    return original(*args)

                dl._merge_and_hash_segments = paused
                task = asyncio.create_task(
                    download_plan(
                        plan,
                        _phase4_config(segmented=True, segment_min_bytes=1, segment_count=2),
                    )
                )
                try:
                    deadline = time.monotonic() + 5
                    while not entered.is_set() and time.monotonic() < deadline:
                        await asyncio.sleep(0.01)
                    if not entered.is_set():
                        raise AssertionError("Merge was never entered")
                    task.cancel()
                    await asyncio.sleep(0.1)
                    if task.done():
                        raise AssertionError("Task finished before merge released")
                    lock_blocked = False
                    try:
                        Journal(out, plan)
                    except RuntimeError as exc:
                        lock_blocked = "Cannot lock" in str(exc)
                    if not lock_blocked:
                        raise AssertionError("Exclusive writer lease was not held")
                finally:
                    release.set()
                    dl._merge_and_hash_segments = original
                try:
                    await task
                    raise AssertionError("Expected CancelledError")
                except asyncio.CancelledError:
                    pass
                part = out / f"{fname}.part"
                if not part.is_file():
                    raise AssertionError("Expected .part retained after merge cancellation")
                return {
                    "lease_blocked_during_merge": True,
                    "cancel_raised": True,
                    "part_retained_bytes": part.stat().st_size,
                }

        await record("merge_cancel_holds_write_lock", merge_cancel)

        # 4. Same-size tamper from server and on local disk.
        async def same_size_tamper() -> dict[str, Any]:
            out = work / "same_size_tamper"
            route = f"/once/{fname}"
            with MockHTTPServer({route: {"data": payload, "corrupt_once": True}}) as srv:
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{srv.base_url}{route}"],
                    size_bytes=len(payload),
                    sha256=payload_sha,
                )
                rep = await download_plan(plan, _phase4_config(max_retries=1))
                if rep.downloaded != 1 or rep.failed != 0:
                    raise AssertionError(f"Tamper recovery failed: {rep}")
                if (out / fname).read_bytes() != payload:
                    raise AssertionError("Downloaded bytes differ from expected payload")
                hits = len(srv.requests_for(route))
                verify_good = verify_manifest(out)
                if verify_good.ok != 1:
                    raise AssertionError(f"verify_manifest unexpectedly failed: {verify_good}")
                target = out / fname
                tampered = b"Z" * len(payload)
                target.write_bytes(tampered)
                verify_bad = verify_manifest(out)
                status = verify_bad.results[0].status
                if status != "checksum_mismatch":
                    raise AssertionError(f"Expected checksum_mismatch, got {status}")
                return {
                    "server_corrupt_once_requests": hits,
                    "recovered_after_retry": True,
                    "local_tamper_same_size": True,
                    "verify_status_after_tamper": status,
                }

        await record("same_size_tamper_detection", same_size_tamper)

        # 5. Cross-version stale segmented files rejected and cleaned.
        async def cross_version() -> dict[str, Any]:
            out = work / "cross_version"
            out.mkdir(parents=True, exist_ok=True)
            route = f"/new_version/{fname}"
            new_payload = (b"V2-" + bytes(range(32))) * 1024
            old_payload = (b"V1-" + bytes(range(32))) * 1024
            if len(new_payload) != len(old_payload):
                raise AssertionError("Fixture sizes should match")
            new_sha = _sha256_bytes(new_payload)
            size = len(new_payload)
            half = size // 2
            dest = out / fname
            # Pre-seed complete segments from an older version with same size.
            for a, b in ((0, half - 1), (half, size - 1)):
                (out / f"{fname}.part.{a}-{b}.seg").write_bytes(old_payload[a : b + 1])
            with MockHTTPServer({route: {"data": new_payload}}) as srv:
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{srv.base_url}{route}"],
                    size_bytes=size,
                    sha256=new_sha,
                )
                cfg = _phase4_config(segmented=True, segment_min_bytes=1, segment_count=2)
                rep = await download_plan(plan, cfg)
                if rep.downloaded != 0 or rep.failed != 1:
                    raise AssertionError(f"Stale segments must be rejected, got {rep}")
                err_type = rep.results[0].error_type
                if err_type != "_ChecksumError":
                    raise AssertionError(f"Expected _ChecksumError, got {err_type}")
                if dest.exists() or list(out.glob("*.seg")):
                    raise AssertionError("Stale/corrupt fragments were not cleaned after rejection")
                rep2 = await download_plan(plan, cfg.model_copy(update={"max_retries": 1}))
                if rep2.downloaded != 1 or dest.read_bytes() != new_payload:
                    raise AssertionError(f"Fresh cross-version recovery failed: {rep2}")
                return {
                    "old_segment_checksum_rejected": err_type,
                    "stale_segments_cleaned": True,
                    "recovery_downloaded_new_version": True,
                    "new_sha256_match": True,
                }

        await record("cross_version_segments", cross_version)

        # 6. Corrupt manifest backup and rewrite.
        async def corrupt_manifest() -> dict[str, Any]:
            out = work / "corrupt_manifest"
            out.mkdir(parents=True, exist_ok=True)
            (out / "manifest.json").write_text("{not valid json", encoding="utf-8")
            route = f"/manifest/{fname}"
            with MockHTTPServer({route: {"data": payload}}) as srv:
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{srv.base_url}{route}"],
                    size_bytes=len(payload),
                    sha256=payload_sha,
                )
                rep = await download_plan(plan, _phase4_config())
                if rep.downloaded != 1:
                    raise AssertionError(f"Download with corrupt manifest failed: {rep}")
                backups = sorted(out.glob("manifest.json.corrupt.*"))
                if not backups:
                    raise AssertionError("Corrupt manifest was not backed up")
                data = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
                if not isinstance(data.get("files"), dict) or len(data["files"]) != 1:
                    raise AssertionError("Rewritten manifest is invalid")
                if verify_manifest(out).ok != 1:
                    raise AssertionError("Rewritten manifest verification failed")
                return {
                    "backup_name": backups[0].name,
                    "rewritten_manifest_files": len(data["files"]),
                    "verify_ok": True,
                }

        await record("corrupt_manifest_recovery", corrupt_manifest)

        # 7. Missing dependency: unavailable validator and missing netCDF4.
        async def missing_dependency() -> dict[str, Any]:
            out = work / "missing_dependency"
            route = f"/cmd/{fname}"
            with MockHTTPServer({route: {"data": payload}}) as srv:
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{srv.base_url}{route}"],
                    size_bytes=len(payload),
                    sha256=payload_sha,
                )
                cmd = "/nonexistent/cmipget-validator-xyz --check {path}"
                validator = make_command_validator(cmd, timeout=2.0)
                vres = validator(out / "does-not-exist.nc", "tos")
                if vres.status != "unavailable":
                    raise AssertionError(f"Expected unavailable validator, got {vres}")
                # Use a tiny real file for missing optional dependency check.
                sample = out / "sample.manifest.json"
                out.mkdir(parents=True, exist_ok=True)
                sample.write_text(
                    json.dumps(
                        {
                            "files": {
                                str(out / "does-not-exist.nc"): {
                                    "filename": "does-not-exist.nc",
                                    "variable_id": "tos",
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                sentinel = object()
                saved = sys.modules.get("netCDF4", sentinel)
                sys.modules["netCDF4"] = None  # type: ignore[assignment]
                try:
                    sci = scientific_audit(sample, local_roots=[str(out)])
                finally:
                    if saved is sentinel:
                        sys.modules.pop("netCDF4", None)
                    else:
                        sys.modules["netCDF4"] = saved  # type: ignore[assignment]
                if sci.get("status") != "unavailable":
                    raise AssertionError(f"Expected science unavailable, got {sci}")
                rep = await download_plan(
                    plan,
                    _phase4_config(validate_cmd=cmd),
                )
                if rep.downloaded != 1 or rep.results[0].readability != "unavailable":
                    raise AssertionError(f"Expected downloaded with unavailable readability: {rep}")
                diag = diagnose(out)
                states = diag.get("states")
                return {
                    "missing_validator_status": vres.status,
                    "missing_validator_detail": vres.detail,
                    "scientific_audit_without_netcdf4": sci.get("status"),
                    "download_readability": rep.results[0].readability,
                    "journal_states": states,
                }

        await record("missing_dependencies", missing_dependency)

        # 8. Processed artifact preservation and tamper refusal.
        async def processed_artifact() -> dict[str, Any]:
            out = work / "processed_artifact"
            route = f"/pp/{fname}"
            with MockHTTPServer({route: {"data": payload}}) as srv:

                class RenameProcessor:
                    async def process(self, file_path: Path, _item: PlannedFile) -> Path:
                        dest = out / "trimmed.nc"
                        file_path.rename(dest)
                        dest.write_bytes(b"trimmed-artifact-data")
                        return dest

                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{srv.base_url}{route}"],
                    size_bytes=len(payload),
                    sha256=payload_sha,
                )
                rep = await download_plan(plan, _phase4_config(), post_processor=RenameProcessor())
                if rep.downloaded != 1 or rep.results[0].filename != "trimmed.nc":
                    raise AssertionError(f"Postprocess failed: {rep}")
                if verify_manifest(out).ok != 1:
                    raise AssertionError("Processed manifest failed verification")
                trimmed = out / "trimmed.nc"
                original = trimmed.read_bytes()
                repaired = repair_plan(out)
                if repaired.files_to_download != 0:
                    raise AssertionError("Processed artifact should be reused by repair_plan")
                if trimmed.read_bytes() != original:
                    raise AssertionError("repair_plan modified processed artifact")
                trimmed.write_bytes(b"tampered-processed")
                refused = False
                try:
                    repair_plan(out)
                except ValueError as exc:
                    refused = "manual recovery" in str(exc)
                if not refused:
                    raise AssertionError("repair_plan did not refuse modified processed artifact")
                return {
                    "processed_filename": "trimmed.nc",
                    "manifest_verify_ok": True,
                    "repair_reused_without_modification": True,
                    "modified_processed_refused": True,
                }

        await record("processed_artifact_safety", processed_artifact)

        # 9. Exclusive writer lock release.
        async def write_lock() -> dict[str, Any]:
            out = work / "write_lock"
            out.mkdir(parents=True, exist_ok=True)
            route = f"/lock/{fname}"
            plan = _make_small_plan(
                out,
                fname,
                [f"http://127.0.0.1:9{route}"],
                size_bytes=len(payload),
                sha256=payload_sha,
            )
            j1 = Journal(out, plan)
            blocked = False
            try:
                try:
                    Journal(out, plan)
                except RuntimeError as exc:
                    blocked = "Cannot lock" in str(exc)
            finally:
                j1.close()
            if not blocked:
                raise AssertionError("Second Journal acquisition was not blocked")
            j2 = Journal(out, plan)
            j2.close()
            return {
                "second_writer_blocked": True,
                "lock_released_after_close": True,
                "error_match": "Cannot lock transfer queue",
            }

        await record("exclusive_write_lock", write_lock)

        # 10. Insufficient disk guard.
        async def disk_insufficient() -> dict[str, Any]:
            out = work / "disk_insufficient"
            out.mkdir(parents=True, exist_ok=True)
            route = f"/disk/{fname}"
            with MockHTTPServer({route: {"data": payload}}) as srv:
                plan = _make_small_plan(
                    out,
                    fname,
                    [f"{srv.base_url}{route}"],
                    size_bytes=len(payload),
                    sha256=payload_sha,
                )
                plan = plan.model_copy(update={"disk_ok": False})
                raised = None
                try:
                    await download_plan(plan, _phase4_config())
                except InsufficientDiskSpaceError as exc:
                    raised = str(exc)
                if raised is None:
                    raise AssertionError("InsufficientDiskSpaceError was not raised")
                if (out / fname).exists() or srv.requests:
                    raise AssertionError("Disk guard allowed a network request or file write")
                return {
                    "error_type": "InsufficientDiskSpaceError",
                    "error": raised[:300],
                    "server_requests": len(srv.requests),
                    "dest_created": False,
                }

        await record("insufficient_disk_space", disk_insufficient)

    try:
        await run_async_scenarios()
        summary = {
            "finished_at": _ISO(),
            "total": len(scenarios),
            "passed": sum(1 for s in scenarios if s["status"] == "passed"),
            "failed": sum(1 for s in scenarios if s["status"] == "failed"),
            "scenarios": scenarios,
            "tmp_dir_cleaned": True,
        }
        summary_path = phase_dir / "results.json"
        _atomic_json(summary_path, summary)
        temp_ctx.cleanup()
        _set_phase(
            run_dir,
            "phase4",
            status="done" if summary["failed"] == 0 else "failed",
            finished_at=summary["finished_at"],
            summary_path=str(summary_path),
            scenarios=scenarios,
            passed=summary["passed"],
            failed=summary["failed"],
            total=summary["total"],
            current_scenario=None,
        )
        log.log(
            f"Phase 4 complete: passed={summary['passed']} failed={summary['failed']} "
            f"total={summary['total']}"
        )
        return summary
    except Exception:
        temp_ctx.cleanup()
        raise


def phase4(run_dir: Path) -> int:
    run_dir = run_dir.expanduser().resolve()
    log = PhaseLogger(run_dir, "phase4")
    try:
        summary = asyncio.run(_phase4_scenarios(run_dir, log))
        return 0 if summary["failed"] == 0 else 1
    except Exception as exc:  # noqa: BLE001
        log.log(f"Phase 4 failed: {type(exc).__name__}: {exc}", level="ERROR")
        _set_phase(
            run_dir,
            "phase4",
            status="failed",
            error=f"{type(exc).__name__}: {exc}",
            failed_at=_ISO(),
        )
        return 1
    finally:
        log.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cmd_status(run_dir: Path) -> int:
    status_path = run_dir / "status.json"
    if not status_path.is_file():
        print(json.dumps({"run_dir": str(run_dir), "status": "not_found"}))
        return 1
    print(status_path.read_text(encoding="utf-8"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p1 = sub.add_parser("phase1", help="Baseline, takeover, SHA-256, readability, science")
    p1.add_argument("--run-dir", required=True)
    p1.add_argument("--incoming", default="/data/incoming/CMIP6_Tos")

    p2 = sub.add_parser("phase2", help="Live ESGF metadata comparison")
    p2.add_argument("--run-dir", required=True)
    p2.add_argument("--incoming", default="/data/incoming/CMIP6_Tos")

    p4 = sub.add_parser("phase4", help="Isolated mock-server fault and recovery scenarios")
    p4.add_argument("--run-dir", required=True)

    ps = sub.add_parser("status", help="Show status.json")
    ps.add_argument("--run-dir", required=True)

    child = sub.add_parser("child-interrupt", help=argparse.SUPPRESS)
    child.add_argument("--url", required=True)
    child.add_argument("--out-dir", required=True)
    child.add_argument("--filename", required=True)
    child.add_argument("--sha256", required=True)
    child.add_argument("--size", type=int, required=True)

    args = parser.parse_args(argv)
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if args.command == "phase1":
        return phase1(Path(args.run_dir), Path(args.incoming))
    if args.command == "phase2":
        return asyncio.run(_phase2_live(Path(args.run_dir).resolve(), Path(args.incoming)))
    if args.command == "phase4":
        return phase4(Path(args.run_dir))
    if args.command == "status":
        return _cmd_status(Path(args.run_dir))
    if args.command == "child-interrupt":
        return _child_interrupt(
            args.url,
            Path(args.out_dir),
            args.filename,
            args.sha256,
            args.size,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
