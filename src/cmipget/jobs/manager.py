from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from cmipget.core.filesystem import file_lock
from cmipget.core.storage import _atomic_write_json, default_jobs_dir
from cmipget.models import DownloadConfig, DownloadPlan, JobRecord
from cmipget.planning.approval import saved, transfer_blocker, validate

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _job_dir(root: Path, job_id: str) -> Path:
    if not _JOB_ID_RE.fullmatch(job_id) or (root / job_id).is_symlink():
        raise ValueError(f"Invalid job_id: {job_id!r}")
    root_resolved = root.resolve()
    jdir = (root_resolved / job_id).resolve()
    if not jdir.is_relative_to(root_resolved):
        raise ValueError(f"Invalid job_id: {job_id!r}")
    return jdir


def _read_worker_pid(jdir: Path) -> int | None:
    pid_file = jdir / "worker.pid"
    if not pid_file.is_file():
        return None
    try:
        return int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int | None, job_id: str | None = None) -> bool:
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 258
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return False

    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            text = proc_stat.read_text(encoding="utf-8", errors="ignore")
            rparen = text.rfind(")")
            if rparen != -1 and len(text) > rparen + 2 and text[rparen + 2] == "Z":
                return False
        except OSError:
            pass

    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.is_file():
        try:
            raw = cmdline_path.read_bytes()
            if raw:
                argv = [
                    part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part
                ]
                if "cmipget._job_worker" not in argv:
                    return False
                if job_id and job_id not in argv:
                    return False
        except OSError:
            pass
    return True


def _worker_lock_held(jdir: Path) -> bool | None:
    lock_file = jdir / "worker.lock"
    if fcntl is None or not lock_file.exists():
        return None
    try:
        with lock_file.open("r+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return None


def _is_worker_alive(jdir: Path, pid: int | None, job_id: str | None) -> bool:
    held = _worker_lock_held(jdir)
    if held is not None:
        return held
    return _pid_alive(pid, job_id)


def _reconcile_unlocked(job: JobRecord, job_file: Path) -> JobRecord:
    jdir = job_file.parent
    pid = job.pid if job.pid is not None else _read_worker_pid(jdir)
    if pid != job.pid:
        job = job.model_copy(update={"pid": pid})
    if (
        job.status in ("queued", "running", "paused")
        and pid is not None
        and not _is_worker_alive(jdir, pid, job.job_id)
        and not _pid_alive(_read_worker_pid(jdir), job.job_id)
    ):
        cancelled = (jdir / "cancel.flag").is_file()
        job = job.model_copy(
            update={
                "status": "cancelled" if cancelled else "failed",
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "error": (
                    "Cancelled by user."
                    if cancelled
                    else (job.error or f"Worker process {pid} is no longer running.")
                ),
            }
        )
        _atomic_write_json(job_file, job.model_dump_json(indent=2))
    return job


def _reconcile_job(job: JobRecord, job_file: Path) -> JobRecord:
    if job.status not in ("queued", "running", "paused"):
        return job
    jdir = job_file.parent
    pid = job.pid if job.pid is not None else _read_worker_pid(jdir)
    if pid is None or _is_worker_alive(jdir, pid, job.job_id):
        return job.model_copy(update={"pid": pid}) if pid != job.pid else job
    with file_lock(jdir / ".job.lock"):
        latest = JobRecord.model_validate_json(job_file.read_text(encoding="utf-8"))
        return _reconcile_unlocked(latest, job_file)


def _dataset_label(plan: DownloadPlan) -> str:
    def summarize(field: str) -> str:
        values = getattr(plan.query, field)
        if not values:
            values = []
            for file in plan.files:
                value = getattr(file, field)
                if value and value not in values:
                    values.append(value)
                    if len(values) > 3:
                        break
        return ", ".join(values[:3]) + (" …" if len(values) > 3 else "")

    parts = [
        plan.query.project.upper(),
        summarize("source_id"),
        summarize("experiment_id"),
        summarize("variable_id"),
        plan.query.years,
    ]
    return " · ".join(part for part in parts if part)


def start_job(
    plan: DownloadPlan,
    config: DownloadConfig | None = None,
    *,
    jobs_dir: str | Path | None = None,
    approved_id: str | None = None,
) -> JobRecord:
    """Persist plan/config and launch a detached background download worker."""
    root = Path(jobs_dir).expanduser().resolve() if jobs_dir else default_jobs_dir()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass

    blocker = transfer_blocker(plan)
    if approved_id is not None:
        frozen, approved = saved(approved_id)
        if not approved or frozen.model_dump_json() != plan.model_dump_json():
            raise ValueError("Job does not match the approved plan")
        validate(plan)
    elif blocker == "insufficient_disk_space":
        raise ValueError(blocker)
    elif blocker:
        raise ValueError(blocker + ": " + plan.confirmation_reason())
    job_id = uuid.uuid4().hex[:12]
    jdir = _job_dir(root, job_id)
    os.mkdir(jdir, 0o700)

    plan_path = jdir / "plan.json"
    config_path = jdir / "config.json"
    job_file = jdir / "job.json"
    report_path = jdir / "report.json"
    log_path = jdir / "worker.log"

    raw_cfg = config or DownloadConfig()
    # Strip proxy credentials before writing config.json; pass ephemeral proxy via env.
    persisted_cfg = raw_cfg.model_copy(update={"proxy": None}) if raw_cfg.proxy else raw_cfg

    _atomic_write_json(plan_path, plan.model_dump_json(indent=2))
    _atomic_write_json(
        config_path,
        persisted_cfg.model_dump_json(indent=2),
        mode=0o600,
    )

    now = datetime.now(timezone.utc).isoformat()
    job = JobRecord(
        job_id=job_id,
        status="queued",
        authorization=dict(
            plan_sha256=hashlib.sha256(plan_path.read_bytes()).hexdigest(),
            approved_id=approved_id,
            config_sha256=hashlib.sha256(config_path.read_bytes()).hexdigest(),
            requires_proxy=bool(raw_cfg.proxy),
            files=plan.total_files,
            bytes_to_download=plan.bytes_to_download,
            max_total_gb=plan.max_total_gb,
            started_at=now,
        ),
        handoff=dict(
            status=f"CMIPGET_JOBS_DIR={shlex.quote(str(root))} cmipget jobs status {job_id} --json",
            verify=f"cmipget verify {shlex.quote(plan.output_dir)} --json",
            repair_preview=f"cmipget repair {shlex.quote(plan.output_dir)} --dry-run --json",
        ),
        created_at=now,
        updated_at=now,
        pid=None,
        output_dir=plan.output_dir,
        total_files=plan.total_files,
        skipped_files=plan.files_skipped,
        dataset_label=_dataset_label(plan),
        size_known=all(f.size_bytes is not None for f in plan.files),
        total_bytes=plan.total_bytes,
        plan_path=str(plan_path),
        report_path=str(report_path),
    )
    _atomic_write_json(job_file, job.model_dump_json(indent=2))

    child_env = os.environ.copy()
    child_env["CMIPGET_JOBS_DIR"] = str(root)
    if raw_cfg.proxy:
        child_env["CMIPGET_WORKER_PROXY"] = raw_cfg.proxy
    else:
        child_env.pop("CMIPGET_WORKER_PROXY", None)

    popen_kwargs: dict[str, Any] = {"env": child_env}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        with log_path.open("ab") as log_fh:
            proc = subprocess.Popen(
                [sys.executable, "-m", "cmipget._job_worker", job_id, str(root)],
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                **popen_kwargs,
            )
    except OSError as exc:
        failed_job = job.model_copy(
            update={
                "status": "failed",
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "error": f"Failed to launch worker: {exc}",
            }
        )
        _atomic_write_json(job_file, failed_job.model_dump_json(indent=2))
        raise

    # Reap child exit status in background so long-lived MCP servers avoid zombies.
    threading.Thread(target=proc.wait, daemon=True).start()
    (jdir / "worker.pid").write_text(str(proc.pid), encoding="utf-8")
    return job.model_copy(update={"pid": proc.pid})


def get_job(job_id: str, *, jobs_dir: str | Path | None = None) -> JobRecord:
    root = Path(jobs_dir).expanduser().resolve() if jobs_dir else default_jobs_dir()
    jdir = _job_dir(root, job_id)
    job_file = jdir / "job.json"
    if not job_file.is_file():
        raise FileNotFoundError(f"Job not found: {job_id}")
    job = JobRecord.model_validate_json(job_file.read_text(encoding="utf-8"))
    return _reconcile_job(job, job_file)


@lru_cache(maxsize=1024)
def _cached_record(path: Path, stamp: tuple) -> JobRecord:
    return JobRecord.model_validate_json(path.read_bytes())


def list_jobs(*, jobs_dir: str | Path | None = None, cached: bool = False) -> list[JobRecord]:
    root = Path(jobs_dir).expanduser().resolve() if jobs_dir else default_jobs_dir()
    if not root.is_dir():
        return []
    out: list[JobRecord] = []
    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir() or not _JOB_ID_RE.fullmatch(child.name):
            continue
        job_file = child / "job.json"
        if job_file.is_file():
            try:
                if cached:
                    st = job_file.stat()
                    job = _cached_record(
                        job_file, (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
                    ).model_copy()
                else:
                    job = JobRecord.model_validate_json(job_file.read_bytes())
                out.append(_reconcile_job(job, job_file))
            except Exception:
                continue
    out.sort(key=lambda j: j.created_at, reverse=True)
    return out


def cancel_job(job_id: str, *, jobs_dir: str | Path | None = None) -> JobRecord:
    root = Path(jobs_dir).expanduser().resolve() if jobs_dir else default_jobs_dir()
    jdir = _job_dir(root, job_id)
    job_file = jdir / "job.json"
    if not job_file.is_file():
        raise FileNotFoundError(f"Job not found: {job_id}")

    with file_lock(jdir / ".job.lock"):
        raw_job = JobRecord.model_validate_json(job_file.read_text(encoding="utf-8"))
        job = _reconcile_unlocked(raw_job, job_file)
        if job.status in ("completed", "completed_with_errors", "failed", "cancelled"):
            return job

        (jdir / "cancel.flag").write_text("1", encoding="utf-8")
        pid = job.pid if job.pid is not None else _read_worker_pid(jdir)
        if (
            os.name != "nt"
            and pid
            and pid != _read_worker_pid(jdir)
            and _pid_alive(pid, job.job_id)
        ):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

        updated = job.model_copy(
            update={
                "status": "cancelled",
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "error": "Cancelled by user.",
            }
        )
        _atomic_write_json(job_file, updated.model_dump_json(indent=2))
        return updated


def read_job_report(job_id: str, *, jobs_dir: str | Path | None = None) -> dict | None:
    root = Path(jobs_dir).expanduser().resolve() if jobs_dir else default_jobs_dir()
    jdir = _job_dir(root, job_id)
    job = get_job(job_id, jobs_dir=root)
    if job.report_path:
        rp = Path(job.report_path).resolve()
        if not rp.is_relative_to(jdir):
            raise ValueError(f"Unsafe report_path outside job dir: {job.report_path}")
        if rp.is_file():
            return json.loads(rp.read_text(encoding="utf-8"))
    return None


PRIORITIES = ("low", "normal", "high")


def _validated_limits(values: object) -> dict[str, int]:
    if not isinstance(values, dict) or set(values) != {"concurrency", "rate_limit_kib"}:
        raise ValueError("Expected concurrency and rate_limit_kib")
    DownloadConfig.model_validate(values, strict=True)
    return values


def effective_config(jdir: Path, config: DownloadConfig) -> DownloadConfig:
    path = jdir / "limits.json"
    if not path.is_file():
        return config
    return config.model_copy(update=_validated_limits(json.loads(path.read_bytes())))


def control(
    job_id: str, action: str, *, digest: str | None = None, limits: dict | None = None
) -> JobRecord:
    root = default_jobs_dir()
    jdir = _job_dir(root, job_id)
    job = get_job(job_id)
    if digest is not None and (not digest or digest != job.authorization.get("plan_sha256")):
        raise ValueError("Review the current plan before controlling this job")
    if action == "cancel":
        return cancel_job(job_id)
    if action == "retry":
        if job.status not in ("failed", "completed_with_errors", "cancelled"):
            raise ValueError("Only failed or cancelled transfers can be retried")
        if _is_worker_alive(jdir, job.pid, job_id):
            raise ValueError("The previous worker is still stopping")
        raw = (jdir / "plan.json").read_bytes()
        cfg = (jdir / "config.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != job.authorization.get(
            "plan_sha256"
        ) or hashlib.sha256(cfg).hexdigest() != job.authorization.get("config_sha256"):
            raise ValueError("Changed or legacy job. Review a fresh plan.")
        config = effective_config(jdir, DownloadConfig.model_validate_json(cfg))
        if config.validate_cmd or job.authorization.get("requires_proxy"):
            raise ValueError("Re-submit with the original external validator or proxy")
        plan = DownloadPlan.model_validate_json(raw)

        validate(plan)
        return start_job(plan, config, approved_id=job.authorization.get("approved_id"))
    with file_lock(jdir / ".job.lock"):
        path = jdir / "job.json"
        job = JobRecord.model_validate_json(path.read_bytes())
        if job.status not in ("running", "queued", "paused"):
            raise ValueError("Job is no longer active")
        flag = jdir / "pause.flag"
        if action == "limits":
            _atomic_write_json(
                jdir / "limits.json", json.dumps(_validated_limits(limits)), mode=0o600
            )
        elif action == "pause":
            flag.touch()
        elif action == "resume":
            flag.unlink(missing_ok=True)
        elif action in PRIORITIES:
            (jdir / "priority.flag").touch()
            job = JobRecord.model_validate({**job.model_dump(), "priority": action})
            _atomic_write_json(path, job.model_dump_json(indent=2))
        else:
            raise ValueError("Unknown action")
    return job
