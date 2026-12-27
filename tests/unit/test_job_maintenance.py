from __future__ import annotations

from pathlib import Path

import pytest

from cmipget.jobs import maintenance, manager
from cmipget.models import JobRecord

_OLD = "2000-01-01T00:00:00+00:00"
_FUTURE = "2999-01-01T00:00:00+00:00"


def _write_job(root: Path, job_id: str, *, status: str, output_dir: Path) -> Path:
    jdir = root / job_id
    jdir.mkdir()
    job = JobRecord(
        job_id=job_id,
        status=status,
        created_at=_OLD,
        updated_at=_OLD,
        output_dir=str(output_dir),
        total_files=1,
        plan_path=str(jdir / "plan.json"),
    )
    (jdir / "job.json").write_text(job.model_dump_json(), encoding="utf-8")
    return jdir


def test_prune_jobs_prunes_expired_terminal_records_and_honors_dry_run(tmp_path: Path) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    terminal = _write_job(jobs, "terminal", status="completed", output_dir=tmp_path / "done")
    active = _write_job(jobs, "active", status="running", output_dir=tmp_path / "active")
    fresh = _write_job(jobs, "fresh", status="failed", output_dir=tmp_path / "fresh")
    (fresh / "job.json").write_text(
        JobRecord.model_validate_json((fresh / "job.json").read_text(encoding="utf-8"))
        .model_copy(update={"updated_at": _FUTURE})
        .model_dump_json(),
        encoding="utf-8",
    )

    preview = maintenance.prune_jobs(jobs, older_than_days=0, dry_run=True)
    assert preview["removed_jobs"] == 1
    assert terminal.exists() and active.exists() and fresh.exists()

    result = maintenance.prune_jobs(jobs, older_than_days=0)
    assert result["removed_jobs"] == 1
    assert not terminal.exists()
    assert active.exists() and fresh.exists()


@pytest.mark.parametrize("days", [float("nan"), float("inf"), -1])
def test_prune_rejects_invalid_age_before_removing_jobs(tmp_path, days):
    job = _write_job(tmp_path, "done", status="completed", output_dir=tmp_path / "data")
    with pytest.raises(ValueError, match="older_than_days"):
        manager.prune_jobs(tmp_path, older_than_days=days)
    assert job.exists()


def test_manager_prune_wrapper_keeps_manager_hooks(tmp_path: Path, monkeypatch) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    jdir = _write_job(jobs, "terminal", status="failed", output_dir=tmp_path / "data")
    (jdir / "worker.pid").write_text("12345", encoding="utf-8")

    monkeypatch.setattr(manager, "_pid_alive", lambda pid, _job_id: pid == 12345)
    live = manager.prune_jobs(jobs, older_than_days=0)
    assert live["removed_jobs"] == 0
    assert jdir.exists()

    def deny_delete(path: Path) -> None:
        raise PermissionError(f"cannot remove {path}")

    monkeypatch.setattr(manager, "_pid_alive", lambda *_: False)
    monkeypatch.setattr(manager.shutil, "rmtree", deny_delete)
    failed = manager.prune_jobs(jobs, older_than_days=0)
    assert failed["removed_jobs"] == failed["freed_bytes"] == 0
    assert "cannot remove" in failed["warnings"][0]
    assert jdir.exists()


def test_dir_size_ignores_symlink_entries(tmp_path: Path) -> None:
    jdir = tmp_path / "job"
    jdir.mkdir()
    (jdir / "job.json").write_bytes(b"12345")
    outside = tmp_path / "outside"
    outside.write_bytes(b"x" * 100)
    (jdir / "link").symlink_to(outside)

    assert maintenance._dir_size(jdir) == 5
