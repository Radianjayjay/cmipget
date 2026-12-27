from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import ExitStack, closing, suppress
from pathlib import Path
from typing import Any

from cmipget.core.filesystem import file_lock as file_lock
from cmipget.core.filesystem import fingerprint as fingerprint
from cmipget.core.filesystem import writer_lock as writer_lock
from cmipget.core.storage import default_jobs_dir
from cmipget.models import DownloadPlan, PlannedFile

_ID = "'$.dataset_id','$.filename','$.size_bytes','$.sha256'"
_SAME = f"json_extract(files.item,{_ID})=json_extract(excluded.item,{_ID})"
_INTR = (
    "UPDATE files SET state='INTERRUPTED',received=received+active,active=0 "
    "WHERE state IN ('PENDING','DOWNLOADING','REFRESHING','VERIFYING','RETRY_WAIT')"
)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS files(dest TEXT PRIMARY KEY,item TEXT,state TEXT,updated REAL,"
    "retry REAL DEFAULT 0,error TEXT,received INTEGER DEFAULT 0,reused INTEGER DEFAULT 0,"
    "wasted INTEGER DEFAULT 0,host TEXT,size INTEGER,active INTEGER DEFAULT 0);"
    "CREATE TABLE IF NOT EXISTS streams(dest TEXT,host TEXT,span TEXT,PRIMARY KEY(dest,host,span));"
    "CREATE TABLE IF NOT EXISTS progress(dest TEXT,host TEXT,span TEXT,bytes INTEGER,bps REAL,"
    "updated REAL,PRIMARY KEY(dest,host,span));"
    "CREATE TABLE IF NOT EXISTS cooldowns(host TEXT PRIMARY KEY,deadline REAL,reason TEXT);"
    "BEGIN IMMEDIATE;CREATE TABLE IF NOT EXISTS current_plan(dest TEXT PRIMARY KEY);"
    f"DELETE FROM current_plan;DELETE FROM progress;DELETE FROM streams;{_INTR};"
    "CREATE TABLE IF NOT EXISTS samples(ts REAL,received INTEGER,completed INTEGER);"
    "CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);"
    "CREATE TABLE IF NOT EXISTS config(plan TEXT);"
)
_UPSERT = (
    "INSERT INTO files(dest,item,state,updated,size) VALUES(?,?,'PENDING',?,?) ON CONFLICT(dest) "
    f"DO UPDATE SET item=excluded.item,size=excluded.size,updated=excluded.updated,state=CASE "
    f"WHEN {_SAME} AND files.state IN ('VERIFIED','COMPLETE') THEN files.state "
    f"WHEN {_SAME} AND files.retry>excluded.updated THEN 'RETRY_WAIT' ELSE 'PENDING' END,"
    f"retry=CASE WHEN {_SAME} AND files.retry>excluded.updated THEN files.retry ELSE 0 END,"
    f"error=CASE WHEN {_SAME} AND (files.state IN ('VERIFIED','COMPLETE') OR "
    "files.retry>excluded.updated) THEN files.error END,active=0"
)


def journal_path(root: Path) -> Path:
    h = hashlib.sha256(str(root.expanduser().resolve()).encode()).hexdigest()
    return default_jobs_dir() / ".transfers" / h / "queue.sqlite"


def _local_queue(d: Path) -> bool:
    with suppress(OSError, IndexError):
        if hasattr(os, "major"):
            dev = d.stat().st_dev
            tag = f"{os.major(dev)}:{os.minor(dev)}"
            return any(
                ln.split(" - ", 1)[1].split()[0] in {"ext4", "xfs", "btrfs"}
                for ln in Path("/proc/self/mountinfo").read_text(errors="replace").splitlines()
                if ln.split()[2] == tag
            )
    return False


def _sig(f: PlannedFile) -> tuple[Any, ...]:
    return (
        f.status,
        f.size_bytes,
        f.sha256,
        f.processed_path,
        f.pending_check,
        tuple(f.urls),
        f.local_source_path,
    )


class _JournalDB:
    def __init__(self, j: Journal, conn: sqlite3.Connection):
        self._j, self._conn, self._dirty = j, conn, False

    def __enter__(self):
        self._dirty = False
        return self

    def __exit__(self, *exc):
        dirty, self._dirty = self._dirty, False
        return self._conn.__exit__(*exc) if dirty else False

    def execute(self, sql: str, params: Any = ()):
        if sql.startswith("INSERT OR REPLACE INTO progress"):
            self._j._pbuf[tuple(params[:3])] = tuple(params[:6])
            return self._j._defer("_ttimer", 0.5, self._j._flush_tel, 1.0)
        if sql.startswith("UPDATE files SET active=?,updated=? WHERE dest=?"):
            self._j._abuf[params[2]] = (params[0], params[1])
            return self._j._defer("_ttimer", 0.5, self._j._flush_tel, 1.0)
        if sql.startswith("DELETE FROM progress WHERE"):
            self._j._pbuf.pop(tuple(params), None)
        self._dirty = True
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)  # noqa: E701


class Journal:
    def __init__(self, root: Path, plan: DownloadPlan):
        self.root, path, self.lease = root, journal_path(root), ExitStack()
        self.request_failures: Counter[str] = Counter()
        self.retry_waits = 0
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.lease.enter_context(writer_lock(root))
            self.lease.enter_context(
                closing(sqlite3.connect(path.with_name("writer.sqlite"), timeout=0))
            ).execute("BEGIN IMMEDIATE")
            self.log = path.with_name("events.jsonl")
            self._conn = self.lease.enter_context(closing(sqlite3.connect(path, timeout=15)))
            self.db, local = _JournalDB(self, self._conn), _local_queue(path.parent)
            if local:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.executescript(_SCHEMA)
            now, self._sig = time.time(), {f.dest_path: _sig(f) for f in plan.files}
            cfg = plan.model_dump_json(exclude={"files", "globus_urls", "kerchunk_urls"})
            with self._conn:
                for sql, p in (
                    ("DELETE FROM cooldowns WHERE deadline<=?", (now,)),
                    ("DELETE FROM samples WHERE ts<?", (now - 86400,)),
                    ("UPDATE files SET retry=0 WHERE retry>0 AND retry<=?", (now,)),
                    ("DELETE FROM config", ()),
                    ("INSERT INTO config VALUES (?)", (cfg,)),
                ):
                    self._conn.execute(sql, p)
                self._conn.executemany(
                    "INSERT INTO current_plan VALUES (?)", ((f.dest_path,) for f in plan.files)
                )
                self._conn.executemany(
                    _UPSERT,
                    [(f.dest_path, f.model_dump_json(), now, f.size_bytes) for f in plan.files],
                )
                skip_dests = [
                    (f.dest_path,)
                    for f in plan.files
                    if f.status in ("skip_verified", "skip_local")
                ]
                if skip_dests:
                    self._conn.executemany(
                        "UPDATE files SET state='PENDING',retry=0 "
                        "WHERE dest=? AND state='RETRY_WAIT'",
                        skip_dests,
                    )
            if local:
                self._conn.execute("PRAGMA synchronous=NORMAL")
            self.pending, self.completed, self.last = 0, 0, time.monotonic()
            self._last_flush, self._pbuf, self._abuf = self.last, {}, {}
            self._ttimer = self.flush_timer = None
            if self.log.exists() and self.log.stat().st_size >= 16 * 1024**2:
                self.log.replace(self.log.with_suffix(".jsonl.1"))
            self.events = self.lease.enter_context(
                self.log.open("a", encoding="utf8", buffering=32768)
            )
        except (sqlite3.OperationalError, OSError) as exc:
            self.lease.close()
            raise RuntimeError(f"Cannot lock transfer queue for {root}: {exc}") from exc
        except BaseException:
            self.lease.close()
            raise

    def _defer(self, attr: str, delay: float, fn, fb_s: float = 0.0) -> None:
        if getattr(self, attr) is None:
            try:
                setattr(self, attr, asyncio.get_running_loop().call_later(delay, fn))
            except RuntimeError:
                if not fb_s or time.monotonic() - self._last_flush >= fb_s:
                    fn()

    def _flush_tx(self) -> None:
        if self._pbuf:
            self._conn.executemany(
                "INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?)", list(self._pbuf.values())
            )
            self._pbuf.clear()
        if self._abuf:
            self._conn.executemany(
                "UPDATE files SET active=?,updated=? WHERE dest=?",
                [(a, ts, d) for d, (a, ts) in self._abuf.items()],
            )
            self._abuf.clear()
        self._last_flush = time.monotonic()

    def _flush_tel(self) -> None:
        self._ttimer = self._ttimer.cancel() if self._ttimer else None
        if self._pbuf or self._abuf:
            try:
                with self._conn:
                    self._flush_tx()
            except sqlite3.ProgrammingError:
                self._pbuf.clear()
                self._abuf.clear()

    def _flush_ev(self) -> None:
        self.flush_timer = self.flush_timer.cancel() if self.flush_timer else None
        if not self.events.closed:
            self.events.flush()

    def event(self, item: PlannedFile, event: str, **fields: Any) -> None:
        if event == "request_failed":
            self.request_failures[fields["error_type"]] += 1
        elif event == "RETRY_WAIT":
            self.retry_waits += 1
        rec = dict(
            ts=time.time(),
            event=event,
            filename=item.filename,
            model=item.source_id,
            experiment=item.experiment_id,
            **fields,
        )
        self.events.write(json.dumps(rec) + "\n")
        self._flush_ev() if event in ("BLOCKED", "CORRUPT", "RETRY_WAIT") else self._defer(
            "flush_timer", 1, self._flush_ev
        )

    def sample(self, n: int = 0, completed: int = 0, *, force: bool = False) -> None:
        self.pending, self.completed = self.pending + n, self.completed + completed
        if (not force and time.monotonic() - self.last < 3) or not (
            self.pending or self.completed or (force and (self._pbuf or self._abuf))
        ):
            return
        with self._conn:
            if force:
                self._flush_tx()
            if self.pending or self.completed:
                self._conn.execute(
                    "INSERT INTO samples VALUES(?,?,?)", (time.time(), self.pending, self.completed)
                )
        self.pending, self.completed, self.last = 0, 0, time.monotonic()

    def mark(
        self,
        item: PlannedFile,
        state: str,
        *,
        retry: float = 0,
        error: str | None = None,
        received: int = 0,
        reused: int = 0,
        wasted: int = 0,
        host: str | None = None,
        active: int = 0,
    ) -> None:
        self._abuf.pop(item.dest_path, None)
        changed = self._sig.get(item.dest_path) != (sig := _sig(item))
        if changed:
            self._sig[item.dest_path] = sig
        base = (state, time.time(), retry, error, received, reused, wasted, host, active)
        tail = (item.model_dump_json(), item.dest_path) if changed else (item.dest_path,)
        with self._conn:
            self._flush_tx()
            self._conn.execute(
                "UPDATE files SET state=?,updated=?,retry=?,error=?,received=received+?,"
                f"reused=?,wasted=wasted+?,host=?,active=?{',item=?' if changed else ''} "
                "WHERE dest=?",
                (*base, *tail),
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

    def close(self) -> None:
        for attr in ("_ttimer", "flush_timer"):
            if t := getattr(self, attr, None):
                setattr(self, attr, t.cancel())
        try:
            with suppress(sqlite3.Error):
                if self._conn.in_transaction:
                    self._conn.rollback()
            self._conn.execute("PRAGMA synchronous=FULL")
            self.sample(force=True)
            with self._conn:
                self._flush_tx()
                self._conn.execute(_INTR)
        finally:
            self.lease.close()


def _open(root: str | Path):
    if not (path := journal_path(Path(root))).is_file():
        raise FileNotFoundError("No saved cmipget queue for this directory")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN")
        sc = db.execute("SELECT 1 FROM sqlite_master WHERE name='current_plan'").fetchone()
        db.execute(
            "CREATE TEMP VIEW current_files AS SELECT files.* FROM files"
            + (" JOIN current_plan USING(dest)" if sc else "")
        )
    except BaseException:
        db.close()
        raise
    return closing(db)
