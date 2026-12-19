"""Private per-output transfer journal. Never execute commands from saved state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

from cmipget.jobs import default_jobs_dir
from cmipget.models import DownloadPlan, PlannedFile
from cmipget.planner import (
    _assert_no_symlink_components,
    _file_matches_local,
    _free_disk_bytes,
    _manifest_key,
    _transfer_limits,
)
from cmipget.sources import file_lock, load_local_roots


def journal_path(root: Path) -> Path:
    key = hashlib.sha256(str(root.expanduser().resolve()).encode()).hexdigest()
    return default_jobs_dir() / ".transfers" / key / "queue.sqlite"


def writer_lock(root: Path):
    return file_lock(root / ".cmipget.writer.lock", blocking=False)


class Journal:
    def __init__(self, root: Path, plan: DownloadPlan):
        self.root = root
        path = journal_path(root)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lease = ExitStack()
        try:
            # The output is shared across job stores. The private lease identifies
            # this queue's live writer when diagnosing a crashed job.
            self.lease.enter_context(writer_lock(root))
            db = self.lease.enter_context(
                closing(sqlite3.connect(path.with_name("writer.sqlite"), timeout=0))
            )
            db.execute("BEGIN IMMEDIATE")
            self._init(path, plan)
        except (sqlite3.OperationalError, OSError) as exc:
            self.lease.close()
            raise RuntimeError(f"Cannot lock transfer queue for {root}: {exc}") from exc
        except BaseException:
            self.lease.close()
            raise

    def _init(self, path, plan):
        self.log = path.with_name("events.jsonl")
        self.db = sqlite3.connect(path, timeout=15)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS files(
            dest TEXT PRIMARY KEY, item TEXT, state TEXT, updated REAL,
            retry REAL DEFAULT 0, error TEXT, received INTEGER DEFAULT 0,
            reused INTEGER DEFAULT 0, wasted INTEGER DEFAULT 0, host TEXT,
            size INTEGER, active INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS streams(
            dest TEXT, host TEXT, span TEXT, PRIMARY KEY(dest,host,span));
        DELETE FROM streams;
        UPDATE files SET state='INTERRUPTED',received=received+active,active=0,retry=0
            WHERE state IN ('DOWNLOADING','REFRESHING','VERIFYING','RETRY_WAIT','PENDING');
        CREATE TABLE IF NOT EXISTS samples(ts REAL, received INTEGER, completed INTEGER);
        CREATE TABLE IF NOT EXISTS config(plan TEXT);
        """)
        with self.db:
            self.db.execute("DELETE FROM samples WHERE ts<?", (time.time() - 86400,))
            self.db.execute("DELETE FROM config")
            self.db.execute(
                "INSERT INTO config VALUES (?)",
                (plan.model_dump_json(exclude={"files", "globus_urls", "kerchunk_urls"}),),
            )
            self.db.executemany(
                """INSERT INTO files(dest,item,state,updated,size)
                VALUES(?,?,'PENDING',?,?) ON CONFLICT(dest) DO UPDATE SET
                item=excluded.item,size=excluded.size,updated=excluded.updated,
                state='PENDING',error=NULL,active=0,retry=0""",
                [(f.dest_path, f.model_dump_json(), time.time(), f.size_bytes) for f in plan.files],
            )
        self.pending = 0
        self.last = time.monotonic()

    def event(self, item: PlannedFile, event: str, **fields: Any) -> None:
        with self.log.open("a", encoding="utf8") as out:
            print(
                json.dumps(
                    dict(
                        ts=time.time(),
                        event=event,
                        filename=item.filename,
                        model=item.source_id,
                        experiment=item.experiment_id,
                        **fields,
                    )
                ),
                file=out,
            )

    def sample(self, n=0, completed=0, *, force=False):
        self.pending += n
        if not force and time.monotonic() - self.last < 3:
            return
        with self.db:
            self.db.execute(
                "INSERT INTO samples VALUES(?,?,?)", (time.time(), self.pending, completed)
            )
        self.pending = 0
        self.last = time.monotonic()

    def mark(
        self,
        item,
        state,
        *,
        retry=0,
        error=None,
        received=0,
        reused=0,
        wasted=0,
        host=None,
        active=0,
    ):
        with self.db:
            self.db.execute(
                """UPDATE files SET state=?, updated=?,retry=?,error=?,
                received=received+?,reused=?,wasted=wasted+?,host=?,active=?,item=? WHERE dest=?""",
                (
                    state,
                    time.time(),
                    retry,
                    error,
                    received,
                    reused,
                    wasted,
                    host,
                    active,
                    item.model_dump_json(),
                    item.dest_path,
                ),
            )
        self.event(
            item,
            state,
            retry=retry,
            error_type=error,
            received=received,
            reused=reused,
            wasted=wasted,
            host=host,
        )

    def close(self):
        try:
            self.sample(force=True)
            with self.db:
                self.db.execute("""UPDATE files SET state='INTERRUPTED',received=received+active,
                    active=0,retry=0 WHERE state IN
                    ('PENDING','DOWNLOADING','REFRESHING','VERIFYING','RETRY_WAIT')""")
        finally:
            self.db.close()
            self.lease.close()


def _open(root):
    path = journal_path(Path(root))
    if not path.is_file():
        raise FileNotFoundError("No saved cmipget queue for this directory")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return closing(db)


def fingerprint(path: Path, sha: str | None) -> tuple:
    st = path.stat()
    return (path, sha, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def diagnose(root: str | Path) -> dict:
    now = time.time()
    with _open(root) as db:
        rows = db.execute("""SELECT state,updated,retry,error,received,reused,wasted,host,
            size,active,json_extract(item,'$.filename') AS filename,
            json_extract(item,'$.source_id') AS model,
            json_extract(item,'$.experiment_id') AS experiment FROM files""").fetchall()
        streams = [
            dict(x)
            for x in db.execute("""SELECT json_extract(item,'$.filename') AS filename,
            streams.host,span FROM streams JOIN files USING(dest)""")
        ]
        rates = {}
        for seconds in (300, 3600, 86400):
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
    finished = sum(x["size"] or 0 for x in rows if x["state"] in ("COMPLETE", "VERIFIED"))
    remaining = sum(x["size"] or 0 for x in rows) - finished
    speed = rates["3600"]["effective_bps"]
    return dict(
        streams=streams,
        eta_seconds=int(remaining / speed) if speed else None,
        states=dict(Counter(x["state"] for x in rows)),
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
        rows = db.execute("SELECT item,state FROM files").fetchall()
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
    missing = [f for f in files if f.status == "download"]
    size = sum(f.size_bytes or 0 for f in missing)
    free = _free_disk_bytes(root)
    disk_ok, exceeds_limit = _transfer_limits(
        free, size, max_gb, any(f.size_bytes is None for f in missing)
    )
    return plan.model_copy(
        update=dict(
            deferred_repair=defer_checks,
            output_dir=str(root),
            files=files,
            total_files=len(files),
            files_to_download=len(missing),
            files_skipped=len(files) - len(missing),
            files_reused_local=sum(f.status == "skip_local" for f in files),
            total_bytes=sum(f.size_bytes or 0 for f in files),
            bytes_to_download=size,
            free_disk_bytes=free,
            disk_ok=disk_ok,
            max_total_gb=max_gb,
            notices=notices,
            exceeds_limit=exceeds_limit,
        )
    )
