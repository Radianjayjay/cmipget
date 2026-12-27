from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from contextlib import closing, suppress
from pathlib import Path

from cmipget.core.filesystem import fcntl as _fcntl
from cmipget.core.filesystem import fingerprint
from cmipget.core.paths import _assert_no_symlink_components
from cmipget.core.space import _free_disk_bytes
from cmipget.jobs.journal import _open, journal_path
from cmipget.jobs.manager import _chk
from cmipget.models import DownloadPlan, PlannedFile
from cmipget.planning.planner import plan_totals
from cmipget.transfer.mirrors import load_local_roots
from cmipget.validation.checksum import _file_matches_local
from cmipget.validation.manifest import _manifest_key

_TERM = {"VERIFIED", "COMPLETE", "CHECK_PENDING", "BLOCKED", "CORRUPT"}
_ACT = ("DOWNLOADING", "REFRESHING", "VERIFYING", "RETRY_WAIT", "PENDING")
_SQL = (
    "SELECT state,updated,retry,error,received,reused,wasted,host,size,active,"
    "json_extract(item,'$.filename') AS filename,json_extract(item,'$.source_id') AS model,"
    "json_extract(item,'$.experiment_id') AS experiment FROM current_files"
)
_STR_P = (
    "SELECT json_extract(item,'$.filename') AS filename,streams.host,streams.span,"
    "coalesce(progress.bytes,0) AS bytes,CASE WHEN progress.updated>? THEN progress.bps ELSE 0 END"
    " AS bps FROM streams JOIN files USING(dest) LEFT JOIN progress ON progress.dest=streams.dest"
    " AND progress.host=streams.host AND progress.span=streams.span"
)


def diagnose(root: str | Path) -> dict:
    return _diagnose(root, None)  # noqa: E701


def _diagnose(root: str | Path, page: int | None, *, advanced: bool = True) -> dict:
    now = time.time()
    with _open(root) as db:
        hosts, errors, total = Counter(), Counter(), 0
        if page is None:
            rows = db.execute(_SQL).fetchall()
        else:
            sc = db.execute("SELECT 1 FROM sqlite_master WHERE name='current_plan'").fetchone()
            if advanced:
                for h, e, c in db.execute(
                    "SELECT host,error,count(*) FROM current_files GROUP BY host,error"
                ):
                    total += c
                    hosts.update({h: c} if h else ())
                    errors.update({e: c} if e else ())
            else:
                tbl = "current_plan" if sc else "files"
                total = db.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0]
            page = min(max(0, page), max(0, (total - 1) // 100))
            sub = (
                "FROM files WHERE dest IN (SELECT dest FROM current_plan ORDER BY dest LIMIT 100"
                " OFFSET ?) ORDER BY dest"
                if sc
                else "FROM current_files ORDER BY dest LIMIT 100 OFFSET ?"
            )
            rows = db.execute(_SQL.replace("FROM current_files", sub), (page * 100,)).fetchall()
        has_p = db.execute("SELECT 1 FROM sqlite_master WHERE name='progress'").fetchone()
        srows = (
            db.execute(_STR_P, (now - 5,))
            if has_p
            else db.execute(
                "SELECT json_extract(item,'$.filename') AS filename,streams.host,span "
                "FROM streams JOIN files USING(dest)"
            )
        )
        streams, rates, eta_spd = [dict(x) for x in srows], {}, 0.0
        for sec in (300, 3600, 86400) if page is None else ():
            net, done, t0 = db.execute(
                "SELECT sum(received),sum(completed),min(ts) FROM samples WHERE ts>?", (now - sec,)
            ).fetchone()
            rates[str(sec)] = {"network_bps": (net or 0) / sec, "effective_bps": (done or 0) / sec}
            if sec == 3600 and done and t0 is not None:
                eta_spd = done / max(1.0, min(3600.0, now - t0))
    active_writer = False
    wlock = Path(root) / ".cmipget.writer.lock"
    if _fcntl is not None:
        if wlock.is_file() and not wlock.is_symlink():
            with suppress(OSError), wlock.open("rb") as fh:
                try:
                    _fcntl.flock(fh.fileno(), _fcntl.LOCK_SH | _fcntl.LOCK_NB)
                except BlockingIOError:
                    active_writer = True
                else:
                    _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
    else:
        lp = journal_path(Path(root)).with_name("writer.sqlite")
        if lp.is_file():
            try:
                with closing(sqlite3.connect(lp, timeout=0)) as lease:
                    lease.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc):
                    active_writer = True
                elif "readonly" not in str(exc):
                    raise
    if not active_writer:
        streams, rows = [], [dict(r) for r in rows]
        for r in rows:
            if r["state"] in _ACT:
                r.update(
                    state="INTERRUPTED", received=r["received"] + r["active"], active=0, retry=0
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
    act = [x for x in rows if x["state"] not in _TERM]
    rem = 0 if not act or any(x["size"] is None for x in act) else sum(x["size"] for x in act)
    eta = max(1, int(rem / eta_spd)) if rem > 0 and eta_spd > 0 else None
    return dict(
        streams=streams,
        eta_seconds=eta,
        states=dict(Counter(x["state"] for x in rows)),
        errors=dict(Counter(x["error"] for x in rows if x["error"])),
        rates=rates,
        bytes={k: sum(x[k] or 0 for x in rows) for k in ("received", "reused", "wasted", "size")},
        verified_bytes=sum(x["size"] or 0 for x in rows if x["state"] == "VERIFIED"),
        files=[dict(x) for x in rows],
    )


def _match(path: Path, f: PlannedFile, defer: bool) -> bool:
    before = fingerprint(path, f.sha256) if path.is_file() else None
    if not _file_matches_local(path, f.size_bytes, f.sha256, verify_existing=not defer):
        return False
    if f.sha256 and not defer:
        f._verified = before
    return True


def repair_plan(
    root: str | Path, max_gb: float | None = 10, *, defer_checks: bool = False
) -> DownloadPlan:
    root = Path(root).expanduser().resolve()
    with _open(root) as db:
        cfg_row = db.execute("SELECT plan FROM config").fetchone()
        _chk(cfg_row is not None and cfg_row[0], "Saved queue is missing plan metadata.")
        plan = DownloadPlan.model_validate_json(cfg_row[0])
        rows = db.execute("SELECT item,state FROM current_files").fetchall()
    _chk(
        len(rows) == plan.total_files,
        "Saved queue does not match the plan. Review a new plan before repair.",
    )
    notices = [n for n in plan.notices if n not in ("CHECK_PENDING", "CHECKSUMS_DEFERRED")]
    if defer_checks:
        notices.append("CHECKSUMS_DEFERRED")
    files, legacy = [], None
    for row in rows:
        f = PlannedFile.model_validate_json(row["item"])
        _chk(Path(f.dest_path).is_absolute(), "Repair requires absolute saved destinations")
        f.pending_check = f.pending_check or (
            "external" if row["state"] == "CHECK_PENDING" else None
        )
        if f.pending_check and "CHECK_PENDING" not in notices:
            notices.append("CHECK_PENDING")
        if f.status == "skip_local":
            pool = Path(f.local_source_path or "")
            ok_r = pool.is_absolute() and any(
                pool.resolve().is_relative_to(b) for b in load_local_roots()
            )
            _chk(ok_r, f"Set CMIPGET_LOCAL_ROOTS to authorize shared file: {pool}")
            _chk(
                not pool.is_symlink() and _match(pool, f, defer_checks),
                f"Shared file missing or changed. Replan the download: {pool}",
            )
        else:
            dest = _assert_no_symlink_components(Path(f.processed_path or f.dest_path), root)
            if "processed_path" not in f.model_fields_set and dest.is_file():
                if legacy is None:
                    m = root / "manifest.json"
                    legacy = {}
                    if m.is_file():
                        try:
                            raw_m = json.loads(m.read_text(encoding="utf-8"))
                            if isinstance(raw_m, dict) and isinstance(raw_m.get("files"), dict):
                                legacy = raw_m["files"]
                        except (OSError, ValueError):
                            legacy = {}
                ent = legacy.get(_manifest_key(root, str(dest)), {})
                _chk(
                    not (ent.get("sha256") and ent["sha256"] != f.sha256),
                    f"Saved checksums disagree. Check processed output manually: {dest}",
                )
            _chk(
                not (f.processed_path and not f.sha256),
                f"Interrupted processing needs manual recovery: {dest}",
            )
            if _match(dest, f, defer_checks):
                f.status = "skip_verified"
            else:
                _chk(not f.processed_path, f"Processed output needs manual recovery: {dest}")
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
