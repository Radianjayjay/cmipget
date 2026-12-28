from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import closing, suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from cmipget.core.filesystem import file_lock
from cmipget.core.storage import default_jobs_dir
from cmipget.models import JobRecord

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TERMINAL_STATUSES = {"completed", "completed_with_errors", "failed", "cancelled"}


def _jobs_root(d: str | Path | None = None) -> Path:
    return Path(d).expanduser().resolve() if d else default_jobs_dir()


def _load_job(p: Path) -> JobRecord:
    return JobRecord.model_validate_json(p.read_bytes())  # noqa: E701


def _iter_job_dirs(root: Path, *, include_unreadable: bool = False):
    if root.is_dir():
        for c in list(root.iterdir()):
            if c.is_symlink() or not c.is_dir() or not _JOB_ID_RE.fullmatch(c.name):
                continue
            jf = c / "job.json"
            try:
                st = os.stat(jf)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                if include_unreadable:
                    yield c, jf
                continue
            if stat.S_ISREG(st.st_mode):
                yield c, jf


def _read_worker_pid(jdir: Path) -> int | None:
    with suppress(OSError, ValueError):
        return int((jdir / "worker.pid").read_text("utf-8").strip())
    return None


def _pid_alive(pid: int | None, job_id: str | None = None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
        k.OpenProcess.restype = ctypes.c_void_p
        if not (h := k.OpenProcess(0x100000, False, pid)):
            return False
        try:
            return k.WaitForSingleObject(ctypes.c_void_p(h), 0) == 258
        finally:
            k.CloseHandle(ctypes.c_void_p(h))
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    with suppress(OSError):
        t = Path(f"/proc/{pid}/stat").read_text("utf-8", errors="ignore")
        if (rp := t.rfind(")")) != -1 and t[rp + 2 : rp + 3] == "Z":
            return False
    with suppress(OSError):
        if raw := Path(f"/proc/{pid}/cmdline").read_bytes():
            argv = [p.decode("utf-8", errors="ignore") for p in raw.split(b"\x00") if p]
            if "cmipget._job_worker" not in argv or (job_id and job_id not in argv):
                return False
    return True


def _lock_held(lf: Path) -> bool | None:
    if fcntl is None or not lf.is_file():
        return None
    with suppress(OSError), lf.open("r+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    return None


def _is_worker_alive(
    jdir: Path,
    pid: int | None,
    job_id: str | None,
    *,
    pid_alive: Callable[[int | None, str | None], bool] | None = None,
) -> bool:
    held = _lock_held(jdir / "worker.lock")
    return held if held is not None else (pid_alive or _pid_alive)(pid, job_id)


def _dir_size(path: Path) -> int:
    total = 0
    for r, _, ns in os.walk(path, followlinks=False):
        for n in ns:
            with suppress(OSError):
                if not (p := Path(r) / n).is_symlink():
                    total += p.stat().st_size
    return total


def _prune_orphan(folder: Path, cutoff: float, protected: set[str], dry_run: bool) -> int:
    """Keep the writer lease in place so an arriving worker uses the same lock."""
    if folder.is_symlink() or not re.fullmatch("[0-9a-f]{64}", folder.name):
        return 0
    lease = folder / "writer.sqlite"
    queue = folder / "queue.sqlite"
    if not queue.is_file() or not lease.is_file() or lease.is_symlink():
        return 0
    mode = "ro" if dry_run else "rw"
    with closing(sqlite3.connect(lease.as_uri() + f"?mode={mode}", uri=True, timeout=0)) as lock:
        if not dry_run:
            lock.execute("BEGIN IMMEDIATE")
        candidates = []
        for path in folder.iterdir():
            if path == lease or (not dry_run and path.name == "writer.sqlite-journal"):
                continue
            if path.name not in {
                "queue.sqlite",
                "queue.sqlite-wal",
                "queue.sqlite-shm",
                "events.jsonl",
                "events.jsonl.1",
                "verified_stats.json",
                ".verified_stats.lock",
            }:
                return 0
            if path.is_symlink() or not path.is_file() or path.stat().st_mtime > cutoff:
                return 0
            candidates.append(path)
        if queue not in candidates:
            return 0
        has_wal = (folder / "queue.sqlite-wal").exists()
        q_uri = queue.as_uri() + ("?mode=ro" if has_wal else "?immutable=1")
        with closing(sqlite3.connect(q_uri, uri=True)) as db:
            config = db.execute("SELECT plan FROM config").fetchone()
            if not config or db.execute(
                "SELECT 1 FROM files WHERE state IS NULL OR state NOT IN ('VERIFIED','COMPLETE') "
                "LIMIT 1"
            ).fetchone():
                return 0
            output = Path(json.loads(config[0])["output_dir"])
        if not output.is_absolute() or str(output) in protected:
            return 0
        if folder.name != hashlib.sha256(str(output).encode()).hexdigest():
            return 0
        if not output.parent.is_dir():
            return 0
        try:
            output.lstat()
        except FileNotFoundError:
            size = sum(path.stat().st_size for path in candidates)
            if not dry_run:
                for path in candidates:
                    if path != queue:
                        path.unlink()
                queue.unlink()
            return size
        return 0


def prune_jobs(
    jobs_dir: Path | None = None,
    *,
    older_than_days: float = 14.0,
    clean_orphans: bool = False,
    dry_run: bool = False,
    pid_alive: Callable[[int | None, str | None], bool] | None = None,
    rmtree: Callable[[Path], object] | None = None,
) -> dict[str, Any]:
    """Remove old terminal job records once their worker and supervisor exit."""
    root = _jobs_root(jobs_dir)
    if not math.isfinite(older_than_days) or older_than_days < 0:
        raise ValueError("older_than_days must be finite and nonnegative")
    cutoff = time.time() - older_than_days * 86400.0
    removed_jobs = removed_transfers = freed_bytes = 0
    protected = set()
    protected_plans: set[str] = set()
    unreadable_jobs = False
    warnings: list[str] = []
    check_pid = pid_alive or _pid_alive
    remove_tree = rmtree or shutil.rmtree

    def _keep_plan(job: JobRecord) -> None:
        if aid := job.authorization.get("approved_id"):
            protected_plans.add(str(aid))

    for child, jf in _iter_job_dirs(root, include_unreadable=True):
        loaded: JobRecord | None = None
        try:
            if jf.is_symlink():
                continue
            ts = os.stat(jf).st_mtime
            loaded = job = _load_job(jf)
            if job.status not in _TERMINAL_STATUSES:
                protected.add(str(Path(job.output_dir).resolve()))
                _keep_plan(job)
                continue
            if _is_worker_alive(
                child, job.pid, job.job_id, pid_alive=check_pid
            ) or check_pid(_read_worker_pid(child), job.job_id):
                _keep_plan(job)
                continue

            with suppress(ValueError):
                ts = max(datetime.fromisoformat(job.updated_at).timestamp(), ts)
            if ts > cutoff:
                _keep_plan(job)
                continue
            size = _dir_size(child)
            if not dry_run:
                with file_lock(child / ".job.lock"):
                    loaded = job2 = _load_job(jf)
                    if job2.status not in _TERMINAL_STATUSES or _is_worker_alive(
                        child, job2.pid, job2.job_id, pid_alive=check_pid
                    ):
                        _keep_plan(job2)
                        continue
                    remove_tree(child)
        except (OSError, ValueError) as exc:
            if loaded is not None:
                _keep_plan(loaded)
            else:
                unreadable_jobs = True
            warnings.append(f"Could not prune {child.name}: {exc}")
            continue
        removed_jobs += 1
        freed_bytes += size

    transfers = root / ".transfers"
    if clean_orphans and transfers.is_dir() and not transfers.is_symlink():
        for folder in transfers.iterdir():
            try:
                size = _prune_orphan(folder, cutoff, protected, dry_run)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                warnings.append(f"Could not prune transfer {folder.name}: {exc}")
                continue
            if size:
                removed_transfers += 1
                freed_bytes += size
    elif transfers.is_dir():
        warnings.append("Transfer queues retained for active transfers and repair.")
    plans_dir = root / ".plans"
    removed_plans = 0
    if not unreadable_jobs and plans_dir.is_dir() and not plans_dir.is_symlink():
        grouped: dict[str, list[Path]] = {}
        for pf in plans_dir.iterdir():
            if pf.is_symlink() or not pf.is_file() or pf.suffix not in (".json", ".approved"):
                continue
            grouped.setdefault(pf.stem, []).append(pf)
        for stem, files in grouped.items():
            if stem in protected_plans:
                continue
            try:
                stats = [(pf, pf.stat()) for pf in files]
                if max(st.st_mtime for _, st in stats) > cutoff:
                    continue
                for pf, st in stats:
                    if not dry_run:
                        pf.unlink(missing_ok=True)
                    removed_plans += 1
                    freed_bytes += st.st_size
            except OSError:
                continue
    return dict(
        removed_jobs=removed_jobs,
        removed_transfers=removed_transfers,
        removed_plans=removed_plans,
        freed_bytes=freed_bytes,
        dry_run=dry_run,
        warnings=warnings,
    )
