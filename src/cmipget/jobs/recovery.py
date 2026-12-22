"""Private per-output transfer journal. Never execute commands from saved state."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from cmipget.core.paths import _assert_no_symlink_components
from cmipget.core.space import _free_disk_bytes
from cmipget.jobs.journal import _open, fingerprint, journal_path
from cmipget.models import DownloadPlan, PlannedFile
from cmipget.planning.planner import plan_totals
from cmipget.transfer.mirrors import load_local_roots
from cmipget.validation.checksum import _file_matches_local
from cmipget.validation.manifest import _manifest_key


def diagnose(root: str | Path) -> dict:
    return _diagnose(root, None)


def _diagnose(root: str | Path, page: int | None, *, advanced=True):
    now = time.time()
    with _open(root) as db:
        sql = """SELECT state,updated,retry,error,received,reused,wasted,host,
            size,active,json_extract(item,'$.filename') AS filename,
            json_extract(item,'$.source_id') AS model,
            json_extract(item,'$.experiment_id') AS experiment FROM current_files"""
        if page is None:
            rows = db.execute(sql).fetchall()
        else:
            counts = (
                db.execute("""SELECT host,error,count(*) FROM current_files
                GROUP BY host,error""")
                if advanced
                else ()
            )
            hosts: Counter[str] = Counter()
            errors: Counter[str] = Counter()
            scoped = db.execute("SELECT 1 FROM sqlite_master WHERE name='current_plan'").fetchone()
            total = 0
            if not advanced:
                total = db.execute(
                    "SELECT count(*) FROM current_plan" if scoped else "SELECT count(*) FROM files"
                ).fetchone()[0]
            for host, error, count in counts:
                total += count
                if host:
                    hosts[host] += count
                if error:
                    errors[error] += count
            page = min(max(0, page), max(0, (total - 1) // 100))
            # Page over the compact key index before loading any JSON records.
            if scoped:
                sql = sql.replace(
                    "FROM current_files",
                    """FROM files WHERE dest IN
                    (SELECT dest FROM current_plan ORDER BY dest LIMIT 100 OFFSET ?)
                    ORDER BY dest""",
                )
            else:
                sql += " ORDER BY dest LIMIT 100 OFFSET ?"
            rows = db.execute(sql, (page * 100,)).fetchall()
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='progress'").fetchone():
            stream_rows = db.execute(
                """
                SELECT json_extract(item,'$.filename') AS filename, streams.host,streams.span,
                coalesce(progress.bytes,0) AS bytes,
                CASE WHEN progress.updated>? THEN progress.bps ELSE 0 END AS bps
                FROM streams JOIN files USING(dest)
                LEFT JOIN progress ON progress.dest=streams.dest AND progress.host=streams.host
                  AND progress.span=streams.span""",
                (now - 5,),
            )
        else:
            stream_rows = db.execute("""SELECT json_extract(item,'$.filename') AS filename,
                streams.host,span FROM streams JOIN files USING(dest)""")
        streams = [dict(x) for x in stream_rows]
        rates = {}
        for seconds in (300, 3600, 86400) if page is None else ():
            net, done = db.execute(
                "SELECT sum(received),sum(completed) FROM samples WHERE ts>?", (now - seconds,)
            ).fetchone()
            rates[str(seconds)] = dict(
                network_bps=(net or 0) / seconds, effective_bps=(done or 0) / seconds
            )
    # A crashed process releases SQLite locks even when its last state survives.
    with closing(
        sqlite3.connect(journal_path(Path(root)).with_name("writer.sqlite"), timeout=0)
    ) as lease:
        try:
            lease.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
        else:
            streams = []
            rows = [dict(row) for row in rows]
            for row in rows:
                if row["state"] in (
                    "DOWNLOADING",
                    "REFRESHING",
                    "VERIFYING",
                    "RETRY_WAIT",
                    "PENDING",
                ):
                    row.update(
                        state="INTERRUPTED",
                        received=row["received"] + row["active"],
                        active=0,
                        retry=0,
                    )
    if page is not None:
        return dict(
            files=[dict(r) for r in rows],
            streams=streams,
            file_count=total,
            page=page,
            host_counts=dict(hosts),
            errors=dict(errors),
        )
    finished = sum(x["size"] or 0 for x in rows if x["state"] in ("COMPLETE", "VERIFIED"))
    remaining = sum(x["size"] or 0 for x in rows) - finished
    speed = rates["3600"]["effective_bps"]
    return dict(
        streams=streams,
        eta_seconds=int(remaining / speed) if speed else None,
        states=dict(Counter(x["state"] for x in rows)),
        errors=dict(Counter(x["error"] for x in rows if x["error"])),
        rates=rates,
        bytes={k: sum(x[k] or 0 for x in rows) for k in ("received", "reused", "wasted", "size")},
        verified_bytes=sum(x["size"] or 0 for x in rows if x["state"] == "VERIFIED"),
        files=[dict(x) for x in rows],
    )


def repair_plan(
    root: str | Path, max_gb: float | None = 10, *, defer_checks: bool = False
) -> DownloadPlan:
    """Recheck disk before retrying. Reuse only the originating user's private plan."""
    root = Path(root).expanduser().resolve()
    with _open(root) as db:
        plan = DownloadPlan.model_validate_json(db.execute("SELECT plan FROM config").fetchone()[0])
        rows = db.execute("SELECT item,state FROM current_files").fetchall()
    if len(rows) != plan.total_files:
        raise ValueError("Saved queue does not match the plan. Review a new plan before repair.")
    notices = [n for n in plan.notices if n not in ("CHECK_PENDING", "CHECKSUMS_DEFERRED")]
    if defer_checks:
        notices.append("CHECKSUMS_DEFERRED")
    files = []
    legacy = None
    for row in rows:
        f = PlannedFile.model_validate_json(row["item"])
        if not Path(f.dest_path).is_absolute():
            raise ValueError("Repair requires absolute saved destinations")
        if row["state"] == "CHECK_PENDING" and not f.pending_check:
            f.pending_check = "external"  # Old queues did not record the validator.
        if f.pending_check and "CHECK_PENDING" not in notices:
            notices.append("CHECK_PENDING")
        if f.status == "skip_local":
            pool = Path(f.local_source_path or "")
            if not pool.is_absolute() or not any(
                pool.resolve().is_relative_to(base) for base in load_local_roots()
            ):
                raise ValueError(f"Set CMIPGET_LOCAL_ROOTS to authorize shared file: {pool}")
            before = fingerprint(pool, f.sha256) if pool.is_file() else None
            if pool.is_symlink() or not _file_matches_local(
                pool, f.size_bytes, f.sha256, verify_existing=not defer_checks
            ):
                raise ValueError(f"Shared file missing or changed. Replan the download: {pool}")
            if f.sha256 and not defer_checks:
                f._verified = before
            files.append(f)
            continue
        dest = _assert_no_symlink_components(Path(f.processed_path or f.dest_path), root)
        if "processed_path" not in f.model_fields_set and dest.is_file():
            # Old queues kept the source checksum even after an in-place transform.
            if legacy is None:
                manifest = root / "manifest.json"
                legacy = (
                    json.loads(manifest.read_text()).get("files", {}) if manifest.is_file() else {}
                )
            entry = legacy.get(_manifest_key(root, str(dest)), {})
            if entry.get("sha256") and entry["sha256"] != f.sha256:
                raise ValueError(
                    f"Saved checksums disagree. Check processed output manually: {dest}"
                )
        if f.processed_path and not f.sha256:
            raise ValueError(f"Interrupted processing needs manual recovery: {dest}")
        before = fingerprint(dest, f.sha256) if dest.is_file() else None
        if _file_matches_local(dest, f.size_bytes, f.sha256, verify_existing=not defer_checks):
            f.status = "skip_verified"
            if not defer_checks and f.sha256:
                f._verified = before
        elif f.processed_path:
            raise ValueError(f"Processed output needs manual recovery: {dest}")
        else:
            f.status = "download"
        files.append(f)
    return plan.model_copy(
        update=dict(
            deferred_repair=defer_checks,
            output_dir=str(root),
            files=files,
            **plan_totals(files, _free_disk_bytes(root), max_gb, notices),
        )
    )
