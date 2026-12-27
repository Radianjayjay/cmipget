from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from cmipget.core.filesystem import file_lock, stat_identity
from cmipget.core.storage import _atomic_write_bytes, _atomic_write_json, default_jobs_dir
from cmipget.jobs import maintenance as _maintenance
from cmipget.jobs.maintenance import (
    _JOB_ID_RE,
    _TERMINAL_STATUSES,
    _iter_job_dirs,
    _jobs_root,
    _load_job,
    _pid_alive,
    _read_worker_pid,
)
from cmipget.models import DownloadConfig, DownloadPlan, JobRecord
from cmipget.planning.approval import saved, transfer_blocker, validate

_dir_size = _maintenance._dir_size
_lock_held = _maintenance._lock_held
_prune_orphan = _maintenance._prune_orphan
PRIORITIES = ("low", "normal", "high")


def _chk(ok: object, msg: str, exc: type[Exception] = ValueError) -> None:
    if not ok:
        raise exc(msg)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: E701


def _save_job(p: Path, j: JobRecord) -> None:
    _atomic_write_json(p, j.model_dump_json(indent=2))  # noqa: E701


def _finish(jf: Path, job: JobRecord, status: str, error: str) -> JobRecord:
    upd = job.model_copy(
        update=dict(
            status=status,
            updated_at=_now_iso(),
            waiting_for=None,
            current_file=None,
            error=error,
        )
    )
    _save_job(jf, upd)
    return upd


def _job_dir(root: Path, job_id: str) -> Path:
    _chk(
        _JOB_ID_RE.fullmatch(job_id) and not (root / job_id).is_symlink(),
        f"Invalid job_id: {job_id!r}",
    )
    r = root.resolve()
    jdir = (r / job_id).resolve()
    _chk(jdir.is_relative_to(r), f"Invalid job_id: {job_id!r}")
    return jdir


def _job_file(jobs_dir: str | Path | None, job_id: str) -> tuple[Path, Path]:
    jdir = _job_dir(_jobs_root(jobs_dir), job_id)
    _chk((jf := jdir / "job.json").is_file(), f"Job not found: {job_id}", FileNotFoundError)
    return jdir, jf


def _is_worker_alive(jdir: Path, pid: int | None, job_id: str | None) -> bool:
    return _maintenance._is_worker_alive(jdir, pid, job_id, pid_alive=_pid_alive)


def _reconcile_unlocked(job: JobRecord, jf: Path) -> JobRecord:
    jdir = jf.parent
    pid = job.pid if job.pid is not None else _read_worker_pid(jdir)
    if pid != job.pid:
        job = job.model_copy(update={"pid": pid})
    if (
        job.status not in _TERMINAL_STATUSES
        and pid is not None
        and not _is_worker_alive(jdir, pid, job.job_id)
        and not _pid_alive(_read_worker_pid(jdir), job.job_id)
    ):
        can = (jdir / "cancel.flag").is_file()
        err = (
            "Cancelled by user."
            if can
            else (job.error or f"Worker process {pid} is no longer running.")
        )
        return _finish(jf, job, "cancelled" if can else "failed", err)
    return job


def _reconcile_job(job: JobRecord, jf: Path) -> JobRecord:
    if job.status in _TERMINAL_STATUSES:
        return job
    jdir, pid = jf.parent, (job.pid if job.pid is not None else _read_worker_pid(jf.parent))
    if pid is None or _is_worker_alive(jdir, pid, job.job_id):
        return job.model_copy(update={"pid": pid}) if pid != job.pid else job
    with file_lock(jdir / ".job.lock"):
        return _reconcile_unlocked(_load_job(jf), jf)


def _dataset_label(plan: DownloadPlan) -> str:
    def _s(k: str) -> str:
        vs = getattr(plan.query, k) or list(
            dict.fromkeys(v for f in plan.files if (v := getattr(f, k)))
        )
        return ", ".join(vs[:3]) + (" …" if len(vs) > 3 else "")

    parts = (
        plan.query.project.upper(),
        _s("source_id"),
        _s("experiment_id"),
        _s("variable_id"),
        plan.query.years,
    )
    return " · ".join(p for p in parts if p)


def start_job(
    plan: DownloadPlan,
    config: DownloadConfig | None = None,
    *,
    jobs_dir: str | Path | None = None,
    approved_id: str | None = None,
) -> JobRecord:
    root = _jobs_root(jobs_dir)
    root.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(root, 0o700)
    if approved_id is not None:
        frozen, approved = saved(approved_id)
        _chk(
            approved and frozen.model_dump_json() == plan.model_dump_json(),
            "Job does not match the approved plan",
        )
        validate(plan)
    elif blocker := transfer_blocker(plan):
        msg = (
            blocker
            if blocker == "insufficient_disk_space"
            else f"{blocker}: {plan.confirmation_reason()}"
        )
        raise ValueError(msg)
    job_id = uuid.uuid4().hex[:12]
    jdir = _job_dir(root, job_id)
    os.mkdir(jdir, 0o700)
    pp, cp, jf = jdir / "plan.json", jdir / "config.json", jdir / "job.json"
    raw_cfg = config or DownloadConfig()
    persisted = raw_cfg.model_copy(update={"proxy": None}) if raw_cfg.proxy else raw_cfg
    pb, cb = plan.model_dump_json(indent=2).encode(), persisted.model_dump_json(indent=2).encode()
    _atomic_write_bytes(pp, pb)
    _atomic_write_bytes(cp, cb, mode=0o600)
    now, qo = _now_iso(), shlex.quote(plan.output_dir)
    job = JobRecord(
        job_id=job_id,
        status="queued",
        created_at=now,
        updated_at=now,
        pid=None,
        output_dir=plan.output_dir,
        total_files=plan.total_files,
        skipped_files=plan.files_skipped,
        dataset_label=_dataset_label(plan),
        total_bytes=plan.total_bytes,
        size_known=all(f.size_bytes is not None for f in plan.files),
        plan_path=str(pp),
        report_path=str(jdir / "report.json"),
        authorization=dict(
            plan_sha256=hashlib.sha256(pb).hexdigest(),
            approved_id=approved_id,
            config_sha256=hashlib.sha256(cb).hexdigest(),
            requires_proxy=bool(raw_cfg.proxy),
            files=plan.total_files,
            bytes_to_download=plan.bytes_to_download,
            max_total_gb=plan.max_total_gb,
            started_at=now,
        ),
        handoff=dict(
            status=f"CMIPGET_JOBS_DIR={shlex.quote(str(root))} cmipget jobs status {job_id} --json",
            verify=f"cmipget verify {qo} --json",
            repair_preview=f"cmipget repair {qo} --dry-run --json",
        ),
    )
    env = {**os.environ, "CMIPGET_JOBS_DIR": str(root)}
    if raw_cfg.proxy:
        env["CMIPGET_WORKER_PROXY"] = raw_cfg.proxy
    else:
        env.pop("CMIPGET_WORKER_PROXY", None)
    kw: dict[str, Any] = {"env": env}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        kw["start_new_session"] = True
    with file_lock(jdir / ".job.lock"):
        _save_job(jf, job)
        try:
            with (jdir / "worker.log").open("ab") as log_fh:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "cmipget._job_worker", job_id, str(root)],
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=log_fh,
                    **kw,
                )
        except OSError as exc:
            _finish(jf, job, "failed", f"Failed to launch worker: {exc}")
            raise
        threading.Thread(target=proc.wait, daemon=True).start()
        (jdir / "worker.pid").write_text(str(proc.pid), encoding="utf-8")
    return job.model_copy(update={"pid": proc.pid})


def get_job(job_id: str, *, jobs_dir: str | Path | None = None) -> JobRecord:
    _, jf = _job_file(jobs_dir, job_id)
    return _reconcile_job(_load_job(jf), jf)


@lru_cache(maxsize=1024)
def _cached_record(path: Path, _stamp: tuple) -> JobRecord:
    return _load_job(path)  # noqa: E701


def list_jobs(*, jobs_dir: str | Path | None = None, cached: bool = False) -> list[JobRecord]:
    out: list[JobRecord] = []
    for _, jf in _iter_job_dirs(_jobs_root(jobs_dir)):
        with suppress(Exception):
            if cached:
                job = _cached_record(jf, stat_identity(jf)).model_copy()
            else:
                job = _load_job(jf)
            out.append(_reconcile_job(job, jf))
    return sorted(out, key=lambda j: j.created_at, reverse=True)


def cancel_job(job_id: str, *, jobs_dir: str | Path | None = None) -> JobRecord:
    jdir, jf = _job_file(jobs_dir, job_id)
    with file_lock(jdir / ".job.lock"):
        if (job := _reconcile_unlocked(_load_job(jf), jf)).status in _TERMINAL_STATUSES:
            return job
        (jdir / "cancel.flag").write_text("1", encoding="utf-8")
        pid = job.pid if job.pid is not None else _read_worker_pid(jdir)
        if os.name != "nt" and pid and pid != _read_worker_pid(jdir) and _pid_alive(pid, job_id):
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
        return _finish(jf, job, "cancelled", "Cancelled by user.")


def read_job_report(job_id: str, *, jobs_dir: str | Path | None = None) -> dict | None:
    root = _jobs_root(jobs_dir)
    jdir, job = _job_dir(root, job_id), get_job(job_id, jobs_dir=root)
    if job.report_path:
        rp = Path(job.report_path).resolve()
        _chk(rp.is_relative_to(jdir), f"Unsafe report_path outside job dir: {job.report_path}")
        if rp.is_file():
            return json.loads(rp.read_text("utf-8"))
    return None


def _validated_limits(values: object) -> dict[str, int]:
    _chk(
        isinstance(values, dict) and set(values) == {"concurrency", "rate_limit_kib"},
        "Expected concurrency and rate_limit_kib",
    )
    DownloadConfig.model_validate(values, strict=True)
    return values  # type: ignore[return-value]


def effective_config(jdir: Path, config: DownloadConfig) -> DownloadConfig:
    if (p := jdir / "limits.json").is_file():
        return config.model_copy(update=_validated_limits(json.loads(p.read_bytes())))
    return config


def control(
    job_id: str, action: str, *, digest: str | None = None, limits: dict | None = None
) -> JobRecord:
    jdir, job = _job_dir(default_jobs_dir(), job_id), get_job(job_id)
    _chk(
        digest is None or (bool(digest) and digest == job.authorization.get("plan_sha256")),
        "Review the current plan before controlling this job",
    )
    if action == "cancel":
        return cancel_job(job_id)
    if action == "retry":
        _chk(
            job.status in ("failed", "completed_with_errors", "cancelled"),
            "Only failed or cancelled transfers can be retried",
        )
        _chk(not _is_worker_alive(jdir, job.pid, job_id), "The previous worker is still stopping")
        raw, cfg = (jdir / "plan.json").read_bytes(), (jdir / "config.json").read_bytes()
        _chk(
            hashlib.sha256(raw).hexdigest() == job.authorization.get("plan_sha256")
            and hashlib.sha256(cfg).hexdigest() == job.authorization.get("config_sha256"),
            "Changed or legacy job. Review a fresh plan.",
        )
        config = effective_config(jdir, DownloadConfig.model_validate_json(cfg))
        _chk(
            not (config.validate_cmd or job.authorization.get("requires_proxy")),
            "Re-submit with the original external validator or proxy",
        )
        plan = DownloadPlan.model_validate_json(raw)
        validate(plan)
        return start_job(plan, config, approved_id=job.authorization.get("approved_id"))
    with file_lock(jdir / ".job.lock"):
        path = jdir / "job.json"
        _chk((job := _load_job(path)).status not in _TERMINAL_STATUSES, "Job is no longer active")
        if action == "limits":
            _atomic_write_json(
                jdir / "limits.json", json.dumps(_validated_limits(limits)), mode=0o600
            )
        elif action == "pause":
            (jdir / "pause.flag").touch()
        elif action == "resume":
            (jdir / "pause.flag").unlink(missing_ok=True)
        elif action in PRIORITIES:
            (jdir / "priority.flag").touch()
            job = job.model_copy(update={"priority": action})
            _save_job(path, job)
        else:
            raise ValueError("Unknown action")
    return job


def prune_jobs(
    jobs_dir: Path | None = None,
    *,
    older_than_days: float = 14.0,
    clean_orphans: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove old terminal job records once their worker and supervisor exit."""
    return _maintenance.prune_jobs(
        jobs_dir,
        older_than_days=older_than_days,
        clean_orphans=clean_orphans,
        dry_run=dry_run,
        pid_alive=_pid_alive,
        rmtree=shutil.rmtree,
    )
