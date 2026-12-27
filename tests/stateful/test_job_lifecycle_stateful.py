"""Stateful Hypothesis tests for background job controls, reconciliation, and retries.

The model drives real ``manager`` / ``_Worker.save`` functions in isolated temporary
job stores. Process launch is replaced with a deterministic fake Process and worker
liveness is controlled explicitly: no network, sleep, signal, or real child process.
"""

from __future__ import annotations

import itertools
import os
import signal
import tempfile
import time as time_module
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from cmipget.jobs import manager
from cmipget.jobs import worker as worker_module
from cmipget.jobs.worker import _Worker
from cmipget.models import DownloadConfig
from tests.fixtures.plans import plan

_ACTIVE = ("queued", "running", "paused")
_TERMINAL = ("completed", "completed_with_errors", "failed", "cancelled")
_RETRYABLE = ("failed", "completed_with_errors", "cancelled")
_WORKER_STATUSES = (
    "running",
    "paused",
    "completed",
    "completed_with_errors",
    "failed",
    "cancelled",
)
_JOB_SETTINGS = settings(
    max_examples=25,
    stateful_step_count=18,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


@dataclass
class JobModel:
    job_id: str
    jdir: Path
    pid: int
    status: str = "queued"
    pause: bool = False
    cancel: bool = False
    terminal_snapshot: bytes | None = None


class JobLifecycleMachine(RuleBasedStateMachine):
    """Sequences of controls, worker checkpoints, crashes, and retries."""

    jobs = Bundle("jobs")

    def __init__(self, base: Path, alive: set[int]) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(dir=base, prefix="job-stateful-")
        self.root = Path(self._tmp.name).resolve()
        self.jobs_dir = self.root / "jobs"
        self.data_dir = self.root / "data"
        self.data_dir.mkdir()
        self._old_jobs_env = os.environ.get("CMIPGET_JOBS_DIR")
        os.environ["CMIPGET_JOBS_DIR"] = str(self.jobs_dir)
        self.alive = alive
        self.alive.clear()
        self.models: dict[str, JobModel] = {}
        self.out_counter = 0

    def teardown(self) -> None:
        if self._old_jobs_env is None:
            os.environ.pop("CMIPGET_JOBS_DIR", None)
        else:
            os.environ["CMIPGET_JOBS_DIR"] = self._old_jobs_env
        try:
            self._tmp.cleanup()
        finally:
            self.alive.clear()

    def _job_file(self, model: JobModel) -> Path:
        return model.jdir / "job.json"

    def _record_terminal(self, model: JobModel) -> None:
        if model.status in _TERMINAL and model.terminal_snapshot is None:
            model.terminal_snapshot = self._job_file(model).read_bytes()

    def _start_worker(self, model: JobModel) -> None:
        """Mirror the real child worker's first save, which persists its pid."""
        _Worker(model.jdir).save({"status": "running", "pid": model.pid})
        disk = manager._load_job(self._job_file(model))
        assert disk.status == "running" and disk.pid == model.pid
        model.status = "running"

    @precondition(lambda self: len(self.models) < 3)
    @rule(target=jobs)
    def start_job(self) -> str:
        self.out_counter += 1
        out = self.data_dir / f"out{self.out_counter}"
        out.mkdir()
        cfg = DownloadConfig(
            solr_fallback=False,
            fallback_node_lookup=False,
            keep_awake=False,
        )
        rec = manager.start_job(plan(out), cfg, jobs_dir=self.jobs_dir)
        assert rec.status == "queued" and rec.pid is not None
        self.alive.add(rec.pid)
        jdir = self.jobs_dir / rec.job_id
        model = JobModel(rec.job_id, jdir, rec.pid)
        self.models[rec.job_id] = model
        self._start_worker(model)
        return rec.job_id

    @rule(
        job_id=jobs,
        status=st.sampled_from(_WORKER_STATUSES),
        waiting=st.sampled_from([None, "retry", "disk"]),
        current=st.sampled_from([None, "0.nc"]),
    )
    def worker_save(
        self, job_id: str, status: str, waiting: str | None, current: str | None
    ) -> None:
        model = self.models[job_id]
        jf = self._job_file(model)
        before = jf.read_bytes()
        update = {"status": status, "waiting_for": waiting, "current_file": current}
        if model.status in _TERMINAL:
            worker = _Worker(model.jdir)
            worker.save(update)
            assert jf.read_bytes() == before
            assert worker.job.status == model.status
            return

        expected = "cancelled" if model.cancel else status
        worker = _Worker(model.jdir)
        worker.save(update)
        disk = manager._load_job(jf)
        assert disk.status == expected
        if expected in _TERMINAL:
            assert disk.waiting_for is None and disk.current_file is None
            if model.cancel and status != "cancelled":
                assert disk.error == "Cancelled by user."
            model.status = expected
            self._record_terminal(model)
        else:
            if expected == "paused":
                assert disk.waiting_for is None
            else:
                assert disk.waiting_for == waiting
            assert disk.current_file == current
            model.status = expected

    @precondition(lambda self: any(model.status in _ACTIVE for model in self.models.values()))
    @rule(job_id=jobs)
    def control_pause(self, job_id: str) -> None:
        model = self.models[job_id]
        if model.status not in _ACTIVE:
            return
        rec = manager.control(job_id, "pause")
        assert rec.status == model.status
        assert (model.jdir / "pause.flag").is_file()
        model.pause = True

    @precondition(lambda self: any(model.status in _ACTIVE for model in self.models.values()))
    @rule(job_id=jobs)
    def control_resume(self, job_id: str) -> None:
        model = self.models[job_id]
        if model.status not in _ACTIVE:
            return
        rec = manager.control(job_id, "resume")
        assert rec.status == model.status
        assert not (model.jdir / "pause.flag").exists()
        model.pause = False

    @rule(job_id=jobs)
    def control_cancel(self, job_id: str) -> None:
        model = self.models[job_id]
        jf = self._job_file(model)
        before = jf.read_bytes()
        rec = manager.control(job_id, "cancel")
        if model.status in _TERMINAL:
            assert rec.status == model.status
            assert jf.read_bytes() == before
            return
        assert rec.status == "cancelled"
        assert rec.error == "Cancelled by user."
        assert rec.waiting_for is None and rec.current_file is None
        assert (model.jdir / "cancel.flag").is_file()
        model.cancel = True
        model.status = "cancelled"
        self._record_terminal(model)

    @precondition(lambda self: any(not model.cancel for model in self.models.values()))
    @rule(job_id=jobs)
    def inject_cancel_flag_race(self, job_id: str) -> None:
        """Model a crash between writing cancel.flag and persisting terminal state."""
        model = self.models[job_id]
        if model.cancel:
            return
        (model.jdir / "cancel.flag").write_text("1", encoding="utf-8")
        model.cancel = True

    @precondition(
        lambda self: any(
            model.status in _ACTIVE and model.pid in self.alive
            for model in self.models.values()
        )
    )
    @rule(job_id=jobs, via_list=st.booleans())
    def worker_crash_and_reconcile(self, job_id: str, via_list: bool) -> None:
        model = self.models[job_id]
        if model.status not in _ACTIVE or model.pid not in self.alive:
            return
        jf = self._job_file(model)
        self.alive.discard(model.pid)
        if via_list:
            rows = manager.list_jobs(jobs_dir=self.jobs_dir)
            rec = next(row for row in rows if row.job_id == job_id)
        else:
            rec = manager.get_job(job_id, jobs_dir=self.jobs_dir)
        expected = "cancelled" if model.cancel else "failed"
        assert rec.status == expected
        assert rec.waiting_for is None and rec.current_file is None
        if model.cancel:
            assert rec.error == "Cancelled by user."
        else:
            assert rec.error == f"Worker process {model.pid} is no longer running."
        model.status = expected
        self._record_terminal(model)
        # A second read is absorbing and byte-for-byte read-only on terminal jobs.
        raw = jf.read_bytes()
        again = manager.get_job(job_id, jobs_dir=self.jobs_dir)
        assert again.status == expected
        assert jf.read_bytes() == raw

    @precondition(
        lambda self: any(
            model.status in _TERMINAL and model.pid in self.alive
            for model in self.models.values()
        )
    )
    @rule(job_id=jobs)
    def worker_exits_after_terminal(self, job_id: str) -> None:
        model = self.models[job_id]
        if model.status not in _TERMINAL or model.pid not in self.alive:
            return
        jf = self._job_file(model)
        before = jf.read_bytes()
        self.alive.discard(model.pid)
        rec = manager.get_job(job_id, jobs_dir=self.jobs_dir)
        assert rec.status == model.status
        assert jf.read_bytes() == before

    @precondition(
        lambda self: (
            len(self.models) < 5
            and any(
                model.status in _RETRYABLE and model.pid not in self.alive
                for model in self.models.values()
            )
        )
    )
    @rule(target=jobs)
    def retry_with_dead_worker(self) -> str:
        eligible = sorted(
            job_id
            for job_id, model in self.models.items()
            if model.status in _RETRYABLE and model.pid not in self.alive
        )
        assert eligible
        job_id = eligible[0]
        model = self.models[job_id]
        old = manager.get_job(job_id, jobs_dir=self.jobs_dir)
        old_before = self._job_file(model).read_bytes()
        rec = manager.control(job_id, "retry")
        assert rec.job_id != job_id
        assert rec.status == "queued" and rec.pid is not None
        assert rec.authorization["plan_sha256"] == old.authorization["plan_sha256"]
        assert self._job_file(model).read_bytes() == old_before
        self.alive.add(rec.pid)
        new_dir = self.jobs_dir / rec.job_id
        assert not (new_dir / "cancel.flag").exists()
        assert not (new_dir / "pause.flag").exists()
        new_model = JobModel(rec.job_id, new_dir, rec.pid)
        self.models[rec.job_id] = new_model
        self._start_worker(new_model)
        return rec.job_id

    @precondition(
        lambda self: any(
            model.status in _RETRYABLE and model.pid in self.alive
            for model in self.models.values()
        )
    )
    @rule(job_id=jobs)
    def retry_rejected_while_worker_stopping(self, job_id: str) -> None:
        model = self.models[job_id]
        if model.status not in _RETRYABLE or model.pid not in self.alive:
            return
        jf = self._job_file(model)
        before = jf.read_bytes()
        with pytest.raises(ValueError, match="previous worker is still stopping"):
            manager.control(job_id, "retry")
        assert jf.read_bytes() == before

    @precondition(
        lambda self: any(model.status not in _RETRYABLE for model in self.models.values())
    )
    @rule(job_id=jobs)
    def retry_rejected_for_nonretryable_status(self, job_id: str) -> None:
        model = self.models[job_id]
        if model.status in _RETRYABLE:
            return
        jf = self._job_file(model)
        before = jf.read_bytes()
        with pytest.raises(ValueError, match="Only failed or cancelled transfers can be retried"):
            manager.control(job_id, "retry")
        assert jf.read_bytes() == before

    @invariant()
    def disk_matches_model_and_terminal_state_is_absorbing(self) -> None:
        for model in self.models.values():
            jf = self._job_file(model)
            raw = jf.read_bytes()
            disk = manager._load_job(jf)
            assert disk.status == model.status
            if model.terminal_snapshot is not None:
                assert raw == model.terminal_snapshot, (
                    f"terminal job {model.job_id} changed after reaching {model.status}"
                )
            assert (model.jdir / "pause.flag").is_file() == model.pause
            assert (model.jdir / "cancel.flag").is_file() == model.cancel


def test_stateful_job_lifecycle_terminal_absorption_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive: set[int] = set()
    pids = itertools.count(2000)

    def fake_popen(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(pid=next(pids), wait=lambda: 0)

    monkeypatch.setattr(manager.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        manager,
        "_pid_alive",
        lambda pid, _job_id=None: bool(pid) and pid in alive,
    )

    def factory() -> JobLifecycleMachine:
        return JobLifecycleMachine(tmp_path, alive)

    run_state_machine_as_test(factory, settings=_JOB_SETTINGS)


def _config() -> DownloadConfig:
    return DownloadConfig(solr_fallback=False, fallback_node_lookup=False, keep_awake=False)


def _restore_signals(previous: dict[signal.Signals, Any]) -> None:
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def test_supervisor_persists_restart_attempts_until_terminal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    monkeypatch.setenv("CMIPGET_JOBS_DIR", str(jobs_dir))
    sleeps: list[int] = []
    child_commands: list[list[str]] = []
    launch_pids = itertools.count(3000)

    def fake_popen(args: list[str], **_kwargs: Any) -> SimpleNamespace:
        if "--child" in args:
            child_commands.append(args)
            return SimpleNamespace(
                pid=9000 + len(child_commands), wait=lambda: 1, poll=lambda: None
            )
        return SimpleNamespace(pid=next(launch_pids), wait=lambda: 0)

    monkeypatch.setattr(manager.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        worker_module,
        "time",
        SimpleNamespace(sleep=sleeps.append, monotonic=time_module.monotonic),
    )
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        out = tmp_path / "out"
        out.mkdir()
        rec = manager.start_job(plan(out), _config(), jobs_dir=jobs_dir)
        monkeypatch.setattr(
            worker_module.sys,
            "argv",
            ["cmipget._job_worker", rec.job_id, str(jobs_dir)],
        )
        assert worker_module.main() == 1
    finally:
        _restore_signals(previous)

    assert len(child_commands) == 4
    assert all("--child" in cmd and rec.job_id in cmd for cmd in child_commands)
    assert sleeps == [1, 2, 4]
    job = manager._load_job(jobs_dir / rec.job_id / "job.json")
    assert job.status == "failed"
    assert job.restarts == 3
    assert job.pid is None
    assert job.waiting_for is None and job.current_file is None
    assert job.error == "Worker exited with 1 after three restarts"


def test_supervisor_stops_on_cancel_flag_or_terminal_job_without_mutating_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    monkeypatch.setenv("CMIPGET_JOBS_DIR", str(jobs_dir))
    launch_pids = itertools.count(4000)
    state: dict[str, Any] = {"child_wait": None, "children": 0}

    def fake_popen(args: list[str], **_kwargs: Any) -> SimpleNamespace:
        if "--child" in args:
            state["children"] += 1
            wait = state["child_wait"]
            assert wait is not None
            return SimpleNamespace(pid=9500 + state["children"], wait=wait, poll=lambda: None)
        return SimpleNamespace(pid=next(launch_pids), wait=lambda: 0)

    monkeypatch.setattr(manager.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        worker_module,
        "time",
        SimpleNamespace(sleep=lambda seconds: pytest.fail(f"unexpected sleep {seconds}"),
                        monotonic=time_module.monotonic),
    )
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        out_a = tmp_path / "out_a"
        out_a.mkdir()
        rec_a = manager.start_job(plan(out_a), _config(), jobs_dir=jobs_dir)
        dir_a, file_a = jobs_dir / rec_a.job_id, jobs_dir / rec_a.job_id / "job.json"
        before_a = file_a.read_bytes()
        state["child_wait"] = lambda: ((dir_a / "cancel.flag").write_text("1"), 7)[1]
        monkeypatch.setattr(
            worker_module.sys,
            "argv",
            ["cmipget._job_worker", rec_a.job_id, str(jobs_dir)],
        )
        assert worker_module.main() == 7
        assert state["children"] == 1
        assert (dir_a / "cancel.flag").is_file()
        assert file_a.read_bytes() == before_a
        job_a = manager._load_job(file_a)
        assert job_a.status == "queued" and job_a.restarts == 0

        out_b = tmp_path / "out_b"
        out_b.mkdir()
        rec_b = manager.start_job(plan(out_b), _config(), jobs_dir=jobs_dir)
        file_b = jobs_dir / rec_b.job_id / "job.json"
        terminal_snapshots = []

        def finish_child() -> int:
            current = manager._load_job(file_b)
            manager._finish(file_b, current, "completed", None)
            terminal_snapshots.append(file_b.read_bytes())
            return 0

        state["child_wait"] = finish_child
        monkeypatch.setattr(
            worker_module.sys,
            "argv",
            ["cmipget._job_worker", rec_b.job_id, str(jobs_dir)],
        )
        assert worker_module.main() == 0
        assert state["children"] == 2
        job_b = manager._load_job(file_b)
        assert job_b.status == "completed" and job_b.restarts == 0
        assert terminal_snapshots == [file_b.read_bytes()]
    finally:
        _restore_signals(previous)
