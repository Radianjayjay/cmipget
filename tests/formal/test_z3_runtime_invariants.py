"""SMT invariants connected to concrete cmipget 0.1.5 implementation tests.

The models cover only the admission branch in ``_dispatch``, the bucket update in
``_Progress``, and the recovery transition in ``journal._INTR``. They do not model
the event loop, task cancellation, network behavior, or SQLite execution. Concrete
tests therefore execute those implementation units at representative boundaries;
the SMT proofs extend their arithmetic/state claims over the stated integer domains.
"""

from __future__ import annotations

import asyncio
import heapq
import sqlite3
import time
from collections import deque
from types import SimpleNamespace

import pytest

from cmipget.jobs.journal import _INTR, _SCHEMA
from cmipget.transfer.errors import _CancelledError
from cmipget.transfer.scheduler import _dispatch, _Progress

z3 = pytest.importorskip("z3")


def _prove_unsat(solver: z3.Solver, label: str) -> None:
    result = solver.check()
    if result != z3.unsat:
        witness = solver.model() if result == z3.sat else None
        pytest.fail(f"{label}: expected UNSAT, got {result} (witness={witness})")


def _sat_witness(solver: z3.Solver, label: str) -> z3.ModelRef:
    result = solver.check()
    if result != z3.sat:
        pytest.fail(f"{label}: expected SAT witness, got {result}")
    return solver.model()


# ---------------------------------------------------------------------------
# Scheduling: a future delayed item cannot block ready work or exceed capacity.
# ---------------------------------------------------------------------------


def test_dispatch_admission_is_work_conserving_and_bounded() -> None:
    active, capacity, ready, delayed = z3.Ints("active capacity ready delayed")
    delayed_due = z3.Bool("delayed_due")
    starts_delayed = z3.And(delayed > 0, delayed_due)
    starts_ready = z3.And(z3.Not(starts_delayed), ready > 0)
    starts = z3.Or(starts_delayed, starts_ready)
    active_next = active + z3.If(starts, 1, 0)
    ready_next = ready - z3.If(starts_ready, 1, 0)
    delayed_next = delayed - z3.If(starts_delayed, 1, 0)

    solver = z3.Solver()
    solver.add(
        capacity > 0,
        active >= 0,
        active < capacity,
        ready >= 0,
        delayed >= 0,
        ready > 0,
        z3.Not(
            z3.And(
                starts,
                active_next <= capacity,
                ready_next >= 0,
                delayed_next >= 0,
                z3.Implies(z3.Not(delayed_due), starts_ready),
            )
        ),
    )
    _prove_unsat(solver, "dispatch ready-work admission and capacity")


def test_dispatch_counterexample_future_delayed_item_preempts_ready_work() -> None:
    """A delayed-first policy violates the ready-work guarantee when its deadline is future."""
    ready, delayed, now, deadline = z3.Ints("ready delayed now deadline")
    solver = z3.Solver()
    solver.add(ready > 0, delayed > 0, now < deadline)
    # Rejected alternative policy: pop delayed work without checking its deadline.
    starts_delayed = delayed > 0
    starts_ready = z3.And(z3.Not(starts_delayed), ready > 0)
    solver.add(z3.Not(starts_ready))

    model = _sat_witness(solver, "future delayed work preempts ready work")
    assert model[ready].as_long() > 0
    assert model[now].as_long() < model[deadline].as_long()


async def test_dispatch_implementation_runs_ready_before_future_delayed() -> None:
    ready = deque([0, 1])
    delayed = [(time.time() + 0.03, 2)]
    starts: list[int] = []
    running = 0
    max_running = 0

    async def run_one(index: int) -> None:
        nonlocal running, max_running
        starts.append(index)
        running += 1
        max_running = max(max_running, running)
        try:
            await asyncio.sleep(0.005)
        finally:
            running -= 1

    await asyncio.wait_for(
        _dispatch(ready, delayed, 2, run_one, None, None), timeout=1
    )

    assert starts == [0, 1, 2]
    assert max_running == 2
    assert not ready and not delayed


async def test_dispatch_implementation_obeys_delayed_deadline_order() -> None:
    now = time.time()
    delayed = [(now + 0.03, 0), (now + 0.01, 2), (now + 0.02, 1)]
    heapq.heapify(delayed)
    starts: list[int] = []

    async def run_one(index: int) -> None:
        starts.append(index)
        await asyncio.sleep(0)

    await asyncio.wait_for(
        _dispatch(deque(), delayed, 1, run_one, None, None), timeout=1
    )

    assert starts == [2, 1, 0]
    assert not delayed


async def test_dispatch_implementation_cancels_idle_backoff_promptly() -> None:
    cancel = asyncio.Event()
    waiting = asyncio.Event()
    transitions: list[bool] = []
    starts: list[int] = []

    async def run_one(index: int) -> None:
        starts.append(index)

    def on_backoff(active: bool) -> None:
        transitions.append(active)
        if active:
            waiting.set()

    task = asyncio.create_task(
        _dispatch(
            deque(), [(time.time() + 30, 0)], 1, run_one, cancel, on_backoff
        )
    )
    await asyncio.wait_for(waiting.wait(), timeout=1)
    cancel.set()
    with pytest.raises(_CancelledError, match="Download cancelled"):
        await asyncio.wait_for(task, timeout=1)

    assert not starts
    assert transitions == [True, False]


async def test_dispatch_implementation_task_cancellation_finishes_active_tasks() -> None:
    started = asyncio.Event()
    finished = asyncio.Event()

    async def run_one(_index: int) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    task = asyncio.create_task(_dispatch(deque([0]), [], 1, run_one, None, None))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    await asyncio.wait_for(finished.wait(), timeout=1)


# ---------------------------------------------------------------------------
# Progress: replacing/clamping buckets conserves the exact accounted byte sum.
# ---------------------------------------------------------------------------


def test_progress_bucket_update_preserves_nonnegative_exact_total() -> None:
    other, old, value = z3.Ints("other old value")
    accounted = other + old
    clamped = z3.If(value >= 0, value, 0)
    accounted_next = other + clamped

    solver = z3.Solver()
    solver.add(other >= 0, old >= 0)
    solver.add(
        z3.Not(
            z3.And(
                accounted_next >= 0,
                accounted_next - accounted == clamped - old,
                clamped >= 0,
            )
        )
    )
    _prove_unsat(solver, "progress bucket exact accounting")


def test_progress_counterexample_without_clamping_can_make_total_negative() -> None:
    other, old, value = z3.Ints("other old value")
    accounted_next = other + value  # Rejected alternative: store the raw value.
    solver = z3.Solver()
    solver.add(other >= 0, old >= 0, accounted_next < 0)
    model = _sat_witness(solver, "unclamped negative progress bucket")
    assert model[other].as_long() + model[value].as_long() < 0


def test_progress_implementation_bucket_replacement_and_segment_cleanup() -> None:
    files = [
        SimpleNamespace(dest_path="done", size_bytes=11, status="skip_verified"),
        SimpleNamespace(dest_path="pending", size_bytes=20, status="download"),
    ]
    progress = _Progress(SimpleNamespace(files=files, total_bytes=31), None)
    assert progress.accounted == 11

    progress.set_bucket("done", 4)
    assert progress.accounted == 4
    progress.add_bucket("done", 6)
    assert progress.accounted == 10
    progress.set_bucket("pending", -100)
    assert progress.accounted == 10
    assert progress.buckets["pending"] == 0

    progress.set_bucket("pending#seg0", 7)
    progress.set_bucket("pending#seg1", 9)
    progress.set_bucket("other#seg0", 5)
    assert progress.accounted == 31
    progress.clear_seg_buckets("pending")
    assert progress.accounted == 15
    assert set(progress.buckets) == {"done", "pending", "other#seg0"}


# ---------------------------------------------------------------------------
# Journal recovery: active bytes move to received exactly once; other states stay.
# ---------------------------------------------------------------------------


JournalState, (
    PENDING,
    DOWNLOADING,
    REFRESHING,
    VERIFYING,
    RETRY_WAIT,
    INTERRUPTED,
    VERIFIED,
    COMPLETE,
    BLOCKED,
) = z3.EnumSort(
    "RecoveryJournalState",
    [
        "PENDING",
        "DOWNLOADING",
        "REFRESHING",
        "VERIFYING",
        "RETRY_WAIT",
        "INTERRUPTED",
        "VERIFIED",
        "COMPLETE",
        "BLOCKED",
    ],
)


def _recoverable(state: z3.DatatypeRef) -> z3.BoolRef:
    return z3.Or(
        state == PENDING,
        state == DOWNLOADING,
        state == REFRESHING,
        state == VERIFYING,
        state == RETRY_WAIT,
    )


def _recovery_step(
    state: z3.DatatypeRef, received: z3.ArithRef, active: z3.ArithRef
) -> tuple[z3.DatatypeRef, z3.ArithRef, z3.ArithRef]:
    recover = _recoverable(state)
    return (
        z3.If(recover, INTERRUPTED, state),
        received + z3.If(recover, active, 0),
        z3.If(recover, 0, active),
    )


def test_journal_recovery_conserves_bytes_and_only_moves_recoverable_states() -> None:
    state = z3.Const("state", JournalState)
    received, active = z3.Ints("received active")
    recover = _recoverable(state)
    state_next, received_next, active_next = _recovery_step(state, received, active)

    solver = z3.Solver()
    solver.add(received >= 0, active >= 0)
    solver.add(
        z3.Not(
            z3.And(
                received_next + active_next == received + active,
                received_next >= received,
                z3.Implies(recover, z3.And(state_next == INTERRUPTED, active_next == 0)),
                z3.Implies(
                    z3.Not(recover),
                    z3.And(
                        state_next == state,
                        received_next == received,
                        active_next == active,
                    ),
                ),
            )
        )
    )
    _prove_unsat(solver, "journal recovery byte/state preservation")


def test_journal_recovery_is_idempotent() -> None:
    state = z3.Const("state", JournalState)
    received, active = z3.Ints("received active")
    once = _recovery_step(state, received, active)
    twice = _recovery_step(*once)

    solver = z3.Solver()
    solver.add(received >= 0, active >= 0)
    solver.add(z3.Or(*(new != old for new, old in zip(twice, once, strict=True))))
    _prove_unsat(solver, "journal recovery idempotence")


def test_journal_recovery_counterexample_dropping_active_bytes() -> None:
    received, active = z3.Ints("received active")
    solver = z3.Solver()
    solver.add(received >= 0, active > 0)
    # Rejected recovery: clear active without first adding it to received.
    received_next, active_next = received, 0
    solver.add(received_next + active_next != received + active)
    model = _sat_witness(solver, "recovery drops active bytes")
    assert model[active].as_long() > 0


def test_journal_recovery_sql_matches_state_and_byte_model() -> None:
    db = sqlite3.connect(":memory:")
    try:
        db.executescript(_SCHEMA)
        rows = [
            ("PENDING", 10, 2),
            ("DOWNLOADING", 20, 3),
            ("REFRESHING", 30, 4),
            ("VERIFYING", 40, 5),
            ("RETRY_WAIT", 50, 6),
            ("INTERRUPTED", 60, 7),
            ("VERIFIED", 70, 8),
            ("COMPLETE", 80, 9),
            ("BLOCKED", 90, 10),
        ]
        db.executemany(
            "INSERT INTO files(dest,state,received,active) VALUES (?,?,?,?)",
            [(state, state, received, active) for state, received, active in rows],
        )
        query = "SELECT dest,state,received,active FROM files ORDER BY dest"
        db.execute(_INTR)
        once = db.execute(query).fetchall()
        db.execute(_INTR)
        actual = db.execute(query).fetchall()
        assert actual == once
    finally:
        db.close()

    expected = []
    for name, received, active in rows:
        if name in {"PENDING", "DOWNLOADING", "REFRESHING", "VERIFYING", "RETRY_WAIT"}:
            expected.append((name, "INTERRUPTED", received + active, 0))
        else:
            expected.append((name, name, received, active))
    assert actual == sorted(expected)
