"""Private per-output transfer journal. Never execute commands from saved state."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

from cmipget.core.filesystem import file_lock
from cmipget.core.storage import default_jobs_dir
from cmipget.models import DownloadPlan, PlannedFile


def journal_path(root: Path) -> Path:
    key = hashlib.sha256(str(root.expanduser().resolve()).encode()).hexdigest()
    return default_jobs_dir() / ".transfers" / key / "queue.sqlite"


def writer_lock(root: Path):
    return file_lock(root / ".cmipget.writer.lock", blocking=False)


def _local_queue(directory: Path) -> bool:
    """WAL requires shared memory. Keep rollback journaling on unknown or network mounts."""
    if not hasattr(os, "major"):
        return False
    try:
        dev = directory.stat().st_dev
        device = f"{os.major(dev)}:{os.minor(dev)}"
        with Path("/proc/self/mountinfo").open(errors="replace") as mounts:
            for line in mounts:
                if line.split()[2] == device:
                    return line.split(" - ", 1)[1].split()[0] in {"ext4", "xfs", "btrfs"}
    except (OSError, IndexError):
        pass
    return False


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
        local = _local_queue(path.parent)
        if local:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS files(
            dest TEXT PRIMARY KEY, item TEXT, state TEXT, updated REAL,
            retry REAL DEFAULT 0, error TEXT, received INTEGER DEFAULT 0,
            reused INTEGER DEFAULT 0, wasted INTEGER DEFAULT 0, host TEXT,
            size INTEGER, active INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS streams(
            dest TEXT, host TEXT, span TEXT, PRIMARY KEY(dest,host,span));
        CREATE TABLE IF NOT EXISTS progress(
            dest TEXT, host TEXT, span TEXT, bytes INTEGER, bps REAL, updated REAL,
            PRIMARY KEY(dest,host,span));
        CREATE TABLE IF NOT EXISTS cooldowns(host TEXT PRIMARY KEY, deadline REAL, reason TEXT);
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS current_plan(dest TEXT PRIMARY KEY);
        DELETE FROM current_plan;
        DELETE FROM progress;
        DELETE FROM streams;
        UPDATE files SET state='INTERRUPTED',received=received+active,active=0
            WHERE state IN ('DOWNLOADING','REFRESHING','VERIFYING','RETRY_WAIT','PENDING');
        CREATE TABLE IF NOT EXISTS samples(ts REAL, received INTEGER, completed INTEGER);
        CREATE TABLE IF NOT EXISTS config(plan TEXT);
        """)
        with self.db:
            self.db.execute("DELETE FROM cooldowns WHERE deadline<=?", (time.time(),))
            self.db.execute("DELETE FROM samples WHERE ts<?", (time.time() - 86400,))
            self.db.executemany(
                "INSERT INTO current_plan VALUES (?)", ((f.dest_path,) for f in plan.files)
            )
            self.db.execute("DELETE FROM config")
            self.db.execute(
                "INSERT INTO config VALUES (?)",
                (plan.model_dump_json(exclude={"files", "globus_urls", "kerchunk_urls"}),),
            )
            self.db.executemany(
                """INSERT INTO files(dest,item,state,updated,size)
                VALUES(?,?,'PENDING',?,?) ON CONFLICT(dest) DO UPDATE SET
                item=excluded.item,size=excluded.size,updated=excluded.updated,
                state=CASE WHEN files.retry > excluded.updated AND files.item=excluded.item
                    THEN 'RETRY_WAIT' ELSE 'PENDING' END,
                retry=CASE WHEN files.item=excluded.item THEN files.retry ELSE 0 END,
                error=CASE WHEN files.retry > excluded.updated AND files.item=excluded.item
                    THEN files.error END,active=0""",
                ((f.dest_path, f.model_dump_json(), time.time(), f.size_bytes) for f in plan.files),
            )
        # The plan is durable before switching to periodic sync for progress.
        if local:
            self.db.execute("PRAGMA synchronous=NORMAL")
        self.pending = self.completed = 0
        self.last = time.monotonic()
        if self.log.exists() and self.log.stat().st_size >= 16 * 1024**2:
            self.log.replace(self.log.with_suffix(".jsonl.1"))
        self.events = self.lease.enter_context(self.log.open("a", encoding="utf8", buffering=32768))
        self.flush_timer: asyncio.TimerHandle | None = None

    def flush_events(self):
        if self.flush_timer:
            self.flush_timer.cancel()
            self.flush_timer = None
        self.events.flush()

    def event(self, item: PlannedFile, event: str, **fields: Any) -> None:
        record = dict(
            ts=time.time(),
            event=event,
            filename=item.filename,
            model=item.source_id,
            experiment=item.experiment_id,
            **fields,
        )
        self.events.write(json.dumps(record) + "\n")
        if event in ("BLOCKED", "CORRUPT", "RETRY_WAIT"):
            self.flush_events()
        elif not self.flush_timer:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self.flush_events()
            else:
                self.flush_timer = loop.call_later(1, self.flush_events)

    def sample(self, n=0, completed=0, *, force=False):
        self.pending += n
        self.completed += completed
        if not force and time.monotonic() - self.last < 3:
            return
        if not (self.pending or self.completed):
            return
        with self.db:
            self.db.execute(
                "INSERT INTO samples VALUES(?,?,?)", (time.time(), self.pending, self.completed)
            )
        self.pending = self.completed = 0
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
            self.db.execute("PRAGMA synchronous=FULL")
            self.sample(force=True)
            with self.db:
                self.db.execute("""UPDATE files SET state='INTERRUPTED',received=received+active,
                    active=0 WHERE state IN
                    ('PENDING','DOWNLOADING','REFRESHING','VERIFYING','RETRY_WAIT')""")
        finally:
            if self.flush_timer:
                self.flush_timer.cancel()
            self.db.close()
            self.lease.close()


def _open(root):
    path = journal_path(Path(root))
    if not path.is_file():
        raise FileNotFoundError("No saved cmipget queue for this directory")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        # Keep the header and file list on one snapshot, including during a plan switch.
        db.execute("BEGIN")
        scoped = db.execute("SELECT 1 FROM sqlite_master WHERE name='current_plan'").fetchone()
        db.execute(
            "CREATE TEMP VIEW current_files AS SELECT files.* FROM files"
            + (" JOIN current_plan USING(dest)" if scoped else "")
        )
    except BaseException:
        db.close()
        raise
    return closing(db)


def fingerprint(path: Path, sha: str | None) -> tuple:
    st = path.stat()
    return (path, sha, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
