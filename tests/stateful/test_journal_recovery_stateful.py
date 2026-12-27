"""Stateful Hypothesis tests for transfer journal recovery and writer exclusion.

Drives the real Journal, read-only diagnose, and repair_plan functions against
isolated temporary output directories and job stores. Unexpected writer exits are
simulated by closing the underlying lease without calling Journal.close(); no
network, sleep, or subprocess is involved.
"""

from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, assume, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from cmipget.jobs.journal import Journal
from cmipget.jobs.recovery import diagnose, repair_plan
from tests.fixtures.plans import plan

_ACTIVE_STATES = ("PENDING", "DOWNLOADING", "REFRESHING", "VERIFYING", "RETRY_WAIT")
_TERMINAL_STATES = ("VERIFIED", "COMPLETE")
_PARTIAL_MARKER = b"partial bytes preserved through recovery"
_JOURNAL_SETTINGS = settings(
    max_examples=15,
    stateful_step_count=14,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


@dataclass
class FileModel:
    state: str = "PENDING"
    received: int = 0
    reused: int = 0
    wasted: int = 0
    active: int = 0
    retry: float = 0.0
    error: str | None = None
    size: int = 0


class JournalRecoveryMachine(RuleBasedStateMachine):
    """Sequences of writes, clean closes, crashes, diagnoses, and reopens."""

    def __init__(self, base: Path) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(dir=base, prefix="journal-stateful-")
        self.root = Path(self._tmp.name).resolve() / "out"
        self.root.mkdir()
        self.jobs_dir = Path(self._tmp.name).resolve() / "jobs"
        self._old_jobs_env = os.environ.get("CMIPGET_JOBS_DIR")
        os.environ["CMIPGET_JOBS_DIR"] = str(self.jobs_dir)
        self.plan = plan(self.root, n=2)
        self.files = {
            item.filename: FileModel(size=item.size_bytes)
            for item in self.plan.files
        }
        self.plan_items = {item.filename: item for item in self.plan.files}
        self.partial_path = self.root / "0.nc.part"
        self.partial_path.write_bytes(_PARTIAL_MARKER)
        self.journal: Journal | None = Journal(self.root, self.plan)

    def teardown(self) -> None:
        if self.journal is not None:
            try:
                self.journal.close()
            except Exception:
                pass
            self.journal = None
        if self._old_jobs_env is None:
            os.environ.pop("CMIPGET_JOBS_DIR", None)
        else:
            os.environ["CMIPGET_JOBS_DIR"] = self._old_jobs_env
        self._tmp.cleanup()

    def _item(self, filename: str) -> Any:
        return self.plan_items[filename]

    def _mark(
        self,
        filename: str,
        state: str,
        *,
        retry: float = 0.0,
        error: str | None = None,
        received: int = 0,
        reused: int = 0,
        wasted: int = 0,
        active: int = 0,
    ) -> None:
        assert self.journal is not None
        self.journal.mark(
            self._item(filename),
            state,
            retry=retry,
            error=error,
            received=received,
            reused=reused,
            wasted=wasted,
            active=active,
        )
        model = self.files[filename]
        model.state = state
        model.retry = retry
        model.error = error
        model.received += received
        model.reused = reused
        model.wasted += wasted
        model.active = active

    def _apply_intr(self) -> None:
        for model in self.files.values():
            if model.state in _ACTIVE_STATES:
                model.state = "INTERRUPTED"
                model.received += model.active
                model.active = 0

    def _apply_reopen(self) -> None:
        now = time.time()
        for model in self.files.values():
            if model.state in _ACTIVE_STATES:
                model.state = "INTERRUPTED"
                model.received += model.active
                model.active = 0
            if model.retry > 0 and model.retry <= now:
                model.retry = 0.0
            if model.state in _TERMINAL_STATES:
                model.active = 0
            elif model.retry > now:
                model.state = "RETRY_WAIT"
                model.active = 0
            else:
                model.state = "PENDING"
                model.retry = 0.0
                model.error = None
                model.active = 0

    def _diagnosed_view(self, filename: str, model: FileModel) -> dict[str, Any]:
        state = model.state
        received = model.received
        active = model.active
        retry = model.retry
        # With no live writer, diagnose reports active rows as interrupted without
        # writing the transformation back to the queue database.
        if self.journal is None and state in _ACTIVE_STATES:
            state = "INTERRUPTED"
            received += active
            active = 0
            retry = 0.0
        return {
            "state": state,
            "received": received,
            "reused": model.reused,
            "wasted": model.wasted,
            "active": active,
            "retry": retry,
            "error": model.error,
            "size": model.size,
        }

    def _normalized_diagnosis(self) -> dict[str, Any]:
        report = diagnose(self.root)
        states: dict[str, int] = {}
        rows: dict[str, dict[str, Any]] = {}
        totals = {
            "received": 0,
            "reused": 0,
            "wasted": 0,
            "active": 0,
            "size": 0,
        }
        for filename, model in self.files.items():
            expected = self._diagnosed_view(filename, model)
            states[expected["state"]] = states.get(expected["state"], 0) + 1
            rows[filename] = expected
            for key in totals:
                totals[key] += expected[key]
        assert report["states"] == states
        assert report["bytes"]["received"] == totals["received"]
        assert report["bytes"]["reused"] == totals["reused"]
        assert report["bytes"]["wasted"] == totals["wasted"]
        assert report["bytes"]["size"] == totals["size"]
        by_name = {row["filename"]: row for row in report["files"]}
        assert set(by_name) == set(self.files)
        for filename, expected in rows.items():
            actual = by_name[filename]
            for key, value in expected.items():
                assert actual[key] == value, f"{filename}.{key}: {actual[key]!r} != {value!r}"
        return {"states": states, "bytes": totals, "rows": rows}

    @precondition(
        lambda self: (
            self.journal is not None
            and any(
                model.state not in (*_TERMINAL_STATES, "RETRY_WAIT")
                for model in self.files.values()
            )
        )
    )
    @rule(
        filename=st.sampled_from(["0.nc", "1.nc"]),
        state=st.sampled_from(["PENDING", "DOWNLOADING", "REFRESHING", "VERIFYING"]),
        received=st.integers(min_value=0, max_value=512),
        reused=st.integers(min_value=0, max_value=64),
        wasted=st.integers(min_value=0, max_value=64),
        active=st.integers(min_value=0, max_value=512),
    )
    def mark_active(
        self,
        filename: str,
        state: str,
        received: int,
        reused: int,
        wasted: int,
        active: int,
    ) -> None:
        assume(self.journal is not None)
        assume(self.files[filename].state not in (*_TERMINAL_STATES, "RETRY_WAIT"))
        self._mark(
            filename,
            state,
            received=received,
            reused=reused,
            wasted=wasted,
            active=active,
        )
        self._normalized_diagnosis()

    @precondition(
        lambda self: (
            self.journal is not None
            and any(
                model.state not in _TERMINAL_STATES
                for model in self.files.values()
            )
        )
    )
    @rule(
        filename=st.sampled_from(["0.nc", "1.nc"]),
        expired=st.booleans(),
        received=st.integers(min_value=0, max_value=256),
        reused=st.integers(min_value=0, max_value=32),
        wasted=st.integers(min_value=0, max_value=32),
        active=st.integers(min_value=0, max_value=256),
    )
    def mark_retry(
        self,
        filename: str,
        expired: bool,
        received: int,
        reused: int,
        wasted: int,
        active: int,
    ) -> None:
        assume(self.journal is not None)
        assume(self.files[filename].state not in _TERMINAL_STATES)
        retry = time.time() - 60.0 if expired else time.time() + 3600.0
        self._mark(
            filename,
            "RETRY_WAIT",
            retry=retry,
            error="HTTP_429",
            received=received,
            reused=reused,
            wasted=wasted,
            active=active,
        )
        self._normalized_diagnosis()

    @precondition(
        lambda self: (
            self.journal is not None
            and any(
                model.state not in _TERMINAL_STATES
                for model in self.files.values()
            )
        )
    )
    @rule(
        filename=st.sampled_from(["0.nc", "1.nc"]),
        state=st.sampled_from(["VERIFIED", "COMPLETE"]),
        received=st.integers(min_value=0, max_value=256),
        reused=st.integers(min_value=0, max_value=32),
        wasted=st.integers(min_value=0, max_value=32),
    )
    def mark_terminal(
        self,
        filename: str,
        state: str,
        received: int,
        reused: int,
        wasted: int,
    ) -> None:
        assume(self.journal is not None)
        assume(self.files[filename].state not in _TERMINAL_STATES)
        self._mark(
            filename,
            state,
            received=received,
            reused=reused,
            wasted=wasted,
            active=0,
        )
        self._normalized_diagnosis()

    @precondition(lambda self: self.journal is not None)
    @rule()
    def close_cleanly(self) -> None:
        assert self.journal is not None
        self.journal.close()
        self.journal = None
        self._apply_intr()
        self._normalized_diagnosis()

    @precondition(lambda self: self.journal is not None)
    @rule()
    def crash_without_close(self) -> None:
        assert self.journal is not None
        self.journal.db.close()
        self.journal.lease.close()
        self.journal = None
        self._normalized_diagnosis()

    @precondition(lambda self: self.journal is None)
    @rule()
    def reopen(self) -> None:
        self.journal = Journal(self.root, self.plan)
        self._apply_reopen()
        self._normalized_diagnosis()

    @precondition(lambda self: self.journal is not None)
    @rule()
    def diagnose_while_writer_live(self) -> None:
        self._normalized_diagnosis()

    @precondition(lambda self: self.journal is None)
    @rule()
    def diagnose_orphan_queue(self) -> None:
        self._normalized_diagnosis()

    @precondition(lambda self: self.journal is not None)
    @rule()
    def second_writer_refused(self) -> None:
        before = self._normalized_diagnosis()
        for store in (self.jobs_dir, self.jobs_dir.with_name("other-jobs")):
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv("CMIPGET_JOBS_DIR", str(store))
                with pytest.raises(RuntimeError, match="Cannot lock transfer queue"):
                    Journal(self.root, self.plan)
        assert self._normalized_diagnosis() == before

    @precondition(lambda self: self.journal is None)
    @rule()
    def repair_plan_preserves_recovery_state(self) -> None:
        before = self._normalized_diagnosis()
        partial_before = self.partial_path.read_bytes()
        repaired = repair_plan(self.root)
        assert repaired.total_files == 2
        assert {item.filename for item in repaired.files} == {"0.nc", "1.nc"}
        assert all(item.status == "download" for item in repaired.files)
        assert self.partial_path.read_bytes() == partial_before == _PARTIAL_MARKER
        assert self._normalized_diagnosis() == before

    @invariant()
    def recovery_model_matches_diagnosis_and_partial_marker(self) -> None:
        self._normalized_diagnosis()
        assert self.partial_path.read_bytes() == _PARTIAL_MARKER
        assert not (self.root / "0.nc").exists()
        assert not (self.root / "1.nc").exists()


def test_stateful_journal_recovery_writer_exclusion_and_partial_preservation(
    tmp_path: Path,
) -> None:
    def factory() -> JournalRecoveryMachine:
        return JournalRecoveryMachine(tmp_path)

    run_state_machine_as_test(factory, settings=_JOURNAL_SETTINGS)
