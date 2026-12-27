"""Z3 SMT formal verification proofs and counterexample witnesses for cmipget 0.1.5.

Each invariant is verified universally by asserting its preconditions and the negation
of the target property in a fresh Z3 Solver and requiring ``z3.unsat`` (no counterexample
exists across the entire mathematical domain). Regressions from 0.1.4 are demonstrated
with explicit ``z3.sat`` counterexample syntheses whose extracted models are checked
directly against the buggy 0.1.4 formulas.
"""

from __future__ import annotations

import pytest

from cmipget.transfer.segmented import _ranges

z3 = pytest.importorskip("z3")

DISK_BUFFER_BYTES = 100 * 1024 * 1024  # 100 MiB
MAX_RANGE_CONNECTIONS = 65536
COUNT_ENTRY_BYTES = 8  # struct.Struct("<Q").size
BACKOFF_BASE_SEC = 60
BACKOFF_CAP_SEC = 21600
MAX_SUPERVISOR_RESTARTS = 3


def _z3_min(a: z3.ArithRef, b: z3.ArithRef) -> z3.ArithRef:
    return z3.If(a <= b, a, b)


def _z3_max(a: z3.ArithRef, b: z3.ArithRef) -> z3.ArithRef:
    return z3.If(a >= b, a, b)


def _prove_unsat(solver: z3.Solver, label: str) -> None:
    """Assert that ``solver`` is UNSAT (negated property has no counterexample)."""
    result = solver.check()
    if result != z3.unsat:
        model = solver.model() if result == z3.sat else None
        pytest.fail(f"{label}: expected UNSAT, got {result} (witness={model})")


def _synthesize_counterexample(solver: z3.Solver, label: str) -> z3.ModelRef:
    """Assert that ``solver`` is SAT and return the synthesized counterexample model."""
    result = solver.check()
    if result != z3.sat:
        pytest.fail(f"{label}: expected SAT counterexample, got {result}")
    return solver.model()


# ---------------------------------------------------------------------------
# INV-01: Segment Partition Exactness
# ---------------------------------------------------------------------------


def _segment_start(i, base, count, rem):
    # The final segment takes the entire remainder. Index count is the end sentinel.
    return i * base + z3.If(i == count, rem, 0)


def _segment_length(i, base, count, rem):
    return base + z3.If(i == count - 1, rem, 0)


def _segment_end(i, base, count, rem):
    return _segment_start(i, base, count, rem) + _segment_length(i, base, count, rem) - 1


@pytest.mark.parametrize("size,count", [(3, 2), (14, 5), (16, 4), (17, 17)])
def test_partition_model_matches_range_layout(size, count):
    base, rem = divmod(size, count)
    modeled = [
        (z3.simplify(_segment_start(i, base, count, rem)).as_long(),
         z3.simplify(_segment_end(i, base, count, rem)).as_long())
        for i in range(count)
    ]
    assert modeled == _ranges(size, count)


def _add_euclidean_partition_preconditions(
    solver: z3.Solver,
    size: z3.ArithRef,
    count: z3.ArithRef,
    base: z3.ArithRef,
    rem: z3.ArithRef,
) -> None:
    solver.add(
        size >= 2,
        count >= 2,
        count <= size,
        size == count * base + rem,
        rem >= 0,
        rem < count,
    )


class TestInv01SegmentPartitionExactness:
    """INV-01: Universal exactness of the final-remainder segment layout."""

    def test_boundaries_start_zero_and_end_s_minus_one(self) -> None:
        size, count, base, rem = z3.Ints("S C base rem")
        solver = z3.Solver()
        _add_euclidean_partition_preconditions(solver, size, count, base, rem)

        start_0 = _segment_start(z3.IntVal(0), base, count, rem)
        end_last = _segment_end(count - 1, base, count, rem)
        solver.add(z3.Not(z3.And(start_0 == 0, end_last == size - 1)))
        _prove_unsat(solver, "INV-01 boundary coverage")

    def test_all_segments_non_empty(self) -> None:
        size, count, base, rem, i = z3.Ints("S C base rem i")
        solver = z3.Solver()
        _add_euclidean_partition_preconditions(solver, size, count, base, rem)
        solver.add(i >= 0, i < count)

        solver.add(z3.Not(_segment_start(i, base, count, rem) <= _segment_end(i, base, count, rem)))
        _prove_unsat(solver, "INV-01 non-empty segment")

    def test_adjacent_segments_contiguous_and_disjoint(self) -> None:
        size, count, base, rem, i = z3.Ints("S C base rem i")
        solver = z3.Solver()
        _add_euclidean_partition_preconditions(solver, size, count, base, rem)
        solver.add(i >= 0, i < count - 1)

        solver.add(
            z3.Not(
                _segment_start(i + 1, base, count, rem) == _segment_end(i, base, count, rem) + 1
            )
        )
        _prove_unsat(solver, "INV-01 contiguity and disjointness")

    def test_distinct_segments_strictly_ordered(self) -> None:
        size, count, base, rem, i, j = z3.Ints("S C base rem i j")
        solver = z3.Solver()
        _add_euclidean_partition_preconditions(solver, size, count, base, rem)
        solver.add(i >= 0, i < j, j < count)

        solver.add(z3.Not(_segment_end(i, base, count, rem) < _segment_start(j, base, count, rem)))
        _prove_unsat(solver, "INV-01 pairwise disjointness")

    def test_total_length_equals_s_by_telescopic_induction(self) -> None:
        """Prove sum_{i=0}^{C-1} length(i) == S via induction on prefix sum P(k) == start(k).

        - Base case: P(0) = start(0) == 0.
        - Step case: for all 0 <= k < C, start(k) + length(k) == start(k + 1).
        - Terminal case: start(C) == S.
        """
        size, count, base, rem, k = z3.Ints("S C base rem k")

        # 1. Base case: start(0) == 0
        s_base = z3.Solver()
        _add_euclidean_partition_preconditions(s_base, size, count, base, rem)
        s_base.add(z3.Not(_segment_start(z3.IntVal(0), base, count, rem) == 0))
        _prove_unsat(s_base, "INV-01 induction base case")

        # 2. Inductive telescopic step: start(k) + length(k) == start(k + 1)
        s_step = z3.Solver()
        _add_euclidean_partition_preconditions(s_step, size, count, base, rem)
        s_step.add(k >= 0, k < count)
        s_step.add(
            z3.Not(
                _segment_start(k, base, count, rem) + _segment_length(k, base, count, rem)
                == _segment_start(k + 1, base, count, rem)
            )
        )
        _prove_unsat(s_step, "INV-01 induction telescopic step")

        # 3. Terminal evaluation: start(C) == S
        s_term = z3.Solver()
        _add_euclidean_partition_preconditions(s_term, size, count, base, rem)
        s_term.add(z3.Not(_segment_start(count, base, count, rem) == size))
        _prove_unsat(s_term, "INV-01 induction terminal sum == S")


# ---------------------------------------------------------------------------
# INV-02 & INV-03: RangeFile Create/Reload Bounds & Offset Safety
# ---------------------------------------------------------------------------


class TestInv02Inv03RangeFileBoundsAndOffsetSafety:
    """INV-02/INV-03 proofs plus CE-03 & CE-04 counterexamples for 0.1.4."""

    def test_range_slots_and_clamping_survive_reopen(self, tmp_path) -> None:
        from cmipget.transfer.ranges import RangeFile

        dest = tmp_path / "sample.nc"
        values = (1, 8, 9, 2**64 - 1)
        with RangeFile(dest, 32, "a" * 64, len(values)) as ranges:
            for index, value in enumerate(values):
                ranges.save(index, value)
            for index in (-1, len(values)):
                with pytest.raises(IndexError):
                    ranges.save(index, 0)

        with RangeFile(dest, 32, "a" * 64, 0) as ranges:
            assert ranges.table.read_bytes() == ranges.header + b"".join(
                value.to_bytes(COUNT_ENTRY_BYTES, "little") for value in values
            )
            assert [ranges.offset(i, 8) for i in range(ranges.count)] == [1, 8, 0, 0]

    def test_valid_index_clamped_offset_and_table_bounds(self) -> None:
        size, count, header_len, seg_len, idx, saved = z3.Ints(
            "S C H L i saved"
        )
        solver = z3.Solver()
        solver.add(
            size >= 2,
            count >= 2,
            count <= _z3_min(size, z3.IntVal(MAX_RANGE_CONNECTIONS)),
            header_len >= 1,
            seg_len >= 1,
            seg_len <= size,
            idx >= 0,
            idx < count,
            saved >= 0,
            saved < 2**64,
        )

        clamped_offset = z3.If(saved <= seg_len, saved, 0)
        write_pos = header_len + idx * COUNT_ENTRY_BYTES
        write_end = write_pos + COUNT_ENTRY_BYTES
        table_end = header_len + count * COUNT_ENTRY_BYTES

        safety = z3.And(
            clamped_offset >= 0,
            clamped_offset <= seg_len,
            write_pos >= header_len,
            write_pos <= table_end - COUNT_ENTRY_BYTES,
            write_end <= table_end,
        )
        solver.add(z3.Not(safety))
        _prove_unsat(solver, "INV-02/INV-03 offset clamping & table write bounds")

    def test_distinct_range_table_slots_never_overlap(self) -> None:
        size, count, header_len, i, j = z3.Ints("S C H i j")
        solver = z3.Solver()
        solver.add(
            size >= 2,
            count >= 2,
            count <= _z3_min(size, z3.IntVal(MAX_RANGE_CONNECTIONS)),
            header_len >= 1,
            i >= 0,
            i < count,
            j >= 0,
            j < count,
            i != j,
        )

        pos_i = header_len + i * COUNT_ENTRY_BYTES
        pos_j = header_len + j * COUNT_ENTRY_BYTES
        disjoint = z3.Or(
            pos_i + COUNT_ENTRY_BYTES <= pos_j,
            pos_j + COUNT_ENTRY_BYTES <= pos_i,
        )
        solver.add(z3.Not(disjoint))
        _prove_unsat(solver, "INV-03 disjoint 8-byte range map slots")

    def test_ce03_unchecked_save_negative_index_corrupts_header(self) -> None:
        """CE-03 (0.1.4): unchecked save(i=-1, v) writes into header [0, H)."""
        size, count, header_len, idx = z3.Ints("S C H i")
        solver = z3.Solver()
        solver.add(
            size >= 2,
            count >= 2,
            count <= _z3_min(size, z3.IntVal(MAX_RANGE_CONNECTIONS)),
            header_len >= 64,
            idx == -1,
        )
        write_pos = header_len + idx * COUNT_ENTRY_BYTES
        # Violation: write starts inside the header region [0, H)
        solver.add(write_pos >= 0, write_pos < header_len)

        model = _synthesize_counterexample(solver, "CE-03 negative index header overwrite")
        h_val = model[header_len].as_long()
        i_val = model[idx].as_long()
        assert i_val == -1
        assert 0 <= h_val + i_val * COUNT_ENTRY_BYTES < h_val

    def test_ce04_unchecked_save_index_c_overflows_table(self) -> None:
        """CE-04 (0.1.4): unchecked save(i=C, v) overflows past table end H + C*8."""
        size, count, header_len, idx = z3.Ints("S C H i")
        solver = z3.Solver()
        solver.add(
            size >= 2,
            count >= 2,
            count <= _z3_min(size, z3.IntVal(MAX_RANGE_CONNECTIONS)),
            header_len >= 64,
            idx == count,
        )
        write_pos = header_len + idx * COUNT_ENTRY_BYTES
        table_end = header_len + count * COUNT_ENTRY_BYTES
        # Violation: write extends beyond the table size
        solver.add(write_pos + COUNT_ENTRY_BYTES > table_end)

        model = _synthesize_counterexample(solver, "CE-04 index == C table overflow")
        h_val = model[header_len].as_long()
        c_val = model[count].as_long()
        i_val = model[idx].as_long()
        assert i_val == c_val
        assert h_val + i_val * COUNT_ENTRY_BYTES + COUNT_ENTRY_BYTES > h_val + c_val * 8


# ---------------------------------------------------------------------------
# INV-06: Disjoint Direct-Write Containment
# ---------------------------------------------------------------------------


class TestInv06DisjointDirectWriteContainment:
    """INV-06: Concurrent direct writes by distinct workers are disjoint and in [0, S)."""

    def test_direct_writes_disjoint_and_contained_in_file(self) -> None:
        size = z3.Int("S")
        a_i, b_i, cur_i, w_i = z3.Ints("a_i b_i cur_i w_i")
        a_j, b_j, cur_j, w_j = z3.Ints("a_j b_j cur_j w_j")
        byte_x = z3.Int("x")

        len_i = b_i - a_i + 1
        len_j = b_j - a_j + 1

        common_preconditions = [
            size >= 2,
            a_i >= 0,
            a_i <= b_i,
            b_i < size,
            a_j >= 0,
            a_j <= b_j,
            b_j < size,
            z3.Or(b_i < a_j, b_j < a_i),  # disjoint inclusive segments
            cur_i >= 0,
            cur_i <= len_i,
            w_i >= 0,
            w_i <= len_i - cur_i,
            cur_j >= 0,
            cur_j <= len_j,
            w_j >= 0,
            w_j <= len_j - cur_j,
        ]

        # 1. Containment in [0, S) and in owning segment [a_k, b_k + 1)
        s_contain = z3.Solver()
        s_contain.add(*common_preconditions)
        containment = z3.And(
            a_i + cur_i >= 0,
            a_i + cur_i + w_i <= b_i + 1,
            a_i + cur_i + w_i <= size,
            a_j + cur_j >= 0,
            a_j + cur_j + w_j <= b_j + 1,
            a_j + cur_j + w_j <= size,
        )
        s_contain.add(z3.Not(containment))
        _prove_unsat(s_contain, "INV-06 write interval containment in [0, S)")

        # 2. Strict disjointness: no byte x belongs to both half-open write intervals
        s_disjoint = z3.Solver()
        s_disjoint.add(*common_preconditions)
        in_i = z3.And(byte_x >= a_i + cur_i, byte_x < a_i + cur_i + w_i)
        in_j = z3.And(byte_x >= a_j + cur_j, byte_x < a_j + cur_j + w_j)
        s_disjoint.add(in_i, in_j)
        _prove_unsat(s_disjoint, "INV-06 write interval disjointness")


# ---------------------------------------------------------------------------
# INV-08: Byte Conservation Law + PostProcessor CE-09 & CE-10 Proofs
# ---------------------------------------------------------------------------


class TestInv08ByteConservationLaw:
    """INV-08: Byte conservation law and 0.1.4 counterexamples (CE-09, CE-10)."""

    def test_byte_conservation_law_holds_universally(self) -> None:
        wire_size, reused, wasted = z3.Ints("S R W")
        downloaded = (wire_size - reused) + wasted

        solver = z3.Solver()
        solver.add(
            wire_size >= 0,
            reused >= 0,
            reused <= wire_size,
            wasted >= 0,
        )
        law = z3.And(
            reused + downloaded == wire_size + wasted,
            reused >= 0,
            downloaded >= 0,
            wasted >= 0,
        )
        solver.add(z3.Not(law))
        _prove_unsat(solver, "INV-08 byte conservation law")

    def test_ce09_postprocessor_size_change_violates_014_conservation(self) -> None:
        """CE-09 (0.1.4): PostProcessor changing S_post != S breaks conservation."""
        wire_size, post_size, reused, wasted = z3.Ints("S S_post R W")
        downloaded = (wire_size - reused) + wasted
        reused_014 = _z3_max(z3.IntVal(0), post_size - downloaded)
        wasted_014 = _z3_max(z3.IntVal(0), downloaded - post_size)

        solver = z3.Solver()
        solver.add(
            wire_size > 0,
            post_size >= 0,
            post_size != wire_size,
            reused == 0,
            wasted == 0,
            # 0.1.4 conservation equation fails against true wire size S
            reused_014 + downloaded != wire_size + wasted_014,
        )

        model = _synthesize_counterexample(solver, "CE-09 PostProcessor size change")
        s_val = model[wire_size].as_long()
        sp_val = model[post_size].as_long()
        d_val = s_val  # R == 0, W == 0
        r_014 = max(0, sp_val - d_val)
        w_014 = max(0, d_val - sp_val)
        assert sp_val != s_val
        assert r_014 + d_val != s_val + w_014
        assert (r_014 != 0) or (w_014 != 0)

    def test_ce10_simultaneous_reuse_and_waste_breaks_014_accounting(self) -> None:
        """CE-10 (0.1.4): When R > 0 and W > 0 (even with S_post == S), 0.1.4 undercounts."""
        wire_size, post_size, reused, wasted = z3.Ints("S S_post R W")
        downloaded = (wire_size - reused) + wasted
        reused_014 = _z3_max(z3.IntVal(0), post_size - downloaded)
        wasted_014 = _z3_max(z3.IntVal(0), downloaded - post_size)

        solver = z3.Solver()
        solver.add(
            wire_size > 0,
            post_size == wire_size,
            reused > 0,
            reused <= wire_size,
            wasted > 0,
            # Both true R and W are strictly undercounted by 0.1.4's mutually-exclusive max(0, ...)
            reused_014 < reused,
            wasted_014 < wasted,
            reused_014 == 0,
            wasted_014 == 0,
        )

        model = _synthesize_counterexample(solver, "CE-10 simultaneous reuse and waste")
        s_val = model[wire_size].as_long()
        r_val = model[reused].as_long()
        w_val = model[wasted].as_long()
        d_val = (s_val - r_val) + w_val
        assert r_val > 0 and w_val > 0
        assert max(0, s_val - d_val) == 0 < r_val
        assert max(0, d_val - s_val) == 0 < w_val


# ---------------------------------------------------------------------------
# INV-13: EWMA Convex-Hull Bounds & Strict Weak Ordering
# ---------------------------------------------------------------------------


class TestInv13EwmaConvexHullAndOrdering:
    """INV-13: EWMA convex-hull invariance, strict weak ordering, and CE-16."""

    def test_ewma_convex_hull_induction_step(self) -> None:
        alpha, b_min, b_max, ewma, sample = z3.Reals("alpha B_min B_max ewma sample")
        ewma_next = alpha * sample + (1 - alpha) * ewma

        solver = z3.Solver()
        solver.add(
            alpha > 0,
            alpha <= 1,
            b_min > 0,
            b_min <= b_max,
            ewma >= b_min,
            ewma <= b_max,
            sample >= b_min,
            sample <= b_max,
        )
        solver.add(z3.Not(z3.And(ewma_next >= b_min, ewma_next <= b_max)))
        _prove_unsat(solver, "INV-13 EWMA convex-hull preservation")

    def test_ewma_ranking_is_strict_weak_ordering(self) -> None:
        """Prove descending EWMA throughput comparison satisfies all 4 SWO axioms."""
        x, y, z = z3.Reals("x y z")

        def lt(a: z3.ArithRef, b: z3.ArithRef) -> z3.BoolRef:
            # Higher EWMA ranks strictly ahead of lower EWMA
            return a > b

        def incomp(a: z3.ArithRef, b: z3.ArithRef) -> z3.BoolRef:
            return z3.And(z3.Not(lt(a, b)), z3.Not(lt(b, a)))

        # 1. Irreflexivity
        s1 = z3.Solver()
        s1.add(lt(x, x))
        _prove_unsat(s1, "INV-13 SWO irreflexivity")

        # 2. Asymmetry
        s2 = z3.Solver()
        s2.add(lt(x, y), lt(y, x))
        _prove_unsat(s2, "INV-13 SWO asymmetry")

        # 3. Transitivity
        s3 = z3.Solver()
        s3.add(lt(x, y), lt(y, z), z3.Not(lt(x, z)))
        _prove_unsat(s3, "INV-13 SWO transitivity")

        # 4. Transitivity of incomparability
        s4 = z3.Solver()
        s4.add(incomp(x, y), incomp(y, z), z3.Not(incomp(x, z)))
        _prove_unsat(s4, "INV-13 SWO transitivity of incomparability")

    def test_ce16_alpha_gt_one_escapes_bounds_and_turns_negative(self) -> None:
        """CE-16: alpha > 1 escapes [B_min, B_max] and can yield negative throughput."""
        alpha, b_min, b_max, ewma, sample = z3.Reals("alpha B_min B_max ewma sample")
        ewma_next = alpha * sample + (1 - alpha) * ewma

        solver = z3.Solver()
        solver.add(
            alpha > 1,
            b_min > 0,
            b_min <= b_max,
            ewma >= b_min,
            ewma <= b_max,
            sample >= b_min,
            sample <= b_max,
            ewma_next < 0,
        )

        model = _synthesize_counterexample(solver, "CE-16 alpha > 1 negative EWMA")
        a_f = float(model[alpha].as_fraction())
        bmin_f = float(model[b_min].as_fraction())
        bmax_f = float(model[b_max].as_fraction())
        e_f = float(model[ewma].as_fraction())
        s_f = float(model[sample].as_fraction())
        next_f = a_f * s_f + (1.0 - a_f) * e_f

        assert a_f > 1.0
        assert 0.0 < bmin_f <= e_f <= bmax_f
        assert bmin_f <= s_f <= bmax_f
        assert next_f < 0.0 < bmin_f


# ---------------------------------------------------------------------------
# INV-14: Backoff Monotonicity, Lower Bound & Cap
# ---------------------------------------------------------------------------


def _pow5_bounded(attempt: z3.ArithRef) -> z3.ArithRef:
    """Exact symbolic representation of 5^a for integer a in [0, 10]."""
    expr: z3.ArithRef = z3.RealVal(5**10)
    for k in range(9, -1, -1):
        expr = z3.If(attempt == k, z3.RealVal(5**k), expr)
    return expr


def _retry_delay_z3(attempt: z3.ArithRef, retry_after: z3.ArithRef) -> z3.ArithRef:
    exp_delay = _z3_min(
        z3.RealVal(BACKOFF_CAP_SEC),
        z3.RealVal(BACKOFF_BASE_SEC) * _pow5_bounded(attempt),
    )
    return _z3_max(retry_after, exp_delay)


class TestInv14BackoffMonotonicityAndBounds:
    """INV-14: delay(a, r) = max(r, min(21600, 60 * 5^a)) for a in [0, 10], r >= 0."""

    def test_monotonic_non_decreasing_in_attempt_and_retry_after(self) -> None:
        a1, a2 = z3.Ints("a1 a2")
        r1, r2 = z3.Reals("r1 r2")

        solver = z3.Solver()
        solver.add(
            a1 >= 0,
            a1 <= a2,
            a2 <= 10,
            r1 >= 0,
            r1 <= r2,
        )
        solver.add(z3.Not(_retry_delay_z3(a1, r1) <= _retry_delay_z3(a2, r2)))
        _prove_unsat(solver, "INV-14 joint monotonicity in (a, r)")

    def test_lower_bound_and_upper_cap(self) -> None:
        attempt = z3.Int("a")
        retry_after = z3.Real("r")

        solver = z3.Solver()
        solver.add(attempt >= 0, attempt <= 10, retry_after >= 0)
        delay = _retry_delay_z3(attempt, retry_after)

        bounds = z3.And(
            delay >= _z3_max(z3.RealVal(BACKOFF_BASE_SEC), retry_after),
            delay <= _z3_max(z3.RealVal(BACKOFF_CAP_SEC), retry_after),
        )
        solver.add(z3.Not(bounds))
        _prove_unsat(solver, "INV-14 lower bound max(60, r) and cap max(21600, r)")

    def test_production_retry_delay_matches_symbolic_formula(self) -> None:
        from cmipget.transfer.errors import _retry_delay

        for attempt in range(11):
            for retry_after in (0, 1, 60, 61, 21599, 21600, 21601, 86400):
                symbolic = z3.simplify(
                    _retry_delay_z3(z3.IntVal(attempt), z3.RealVal(retry_after))
                )
                expected = _retry_delay(attempt, retry_after)
                assert z3.is_rational_value(symbolic)
                assert float(symbolic.as_fraction()) == expected, (attempt, retry_after)


# ---------------------------------------------------------------------------
# INV-22: Closed-Interval Year Overlap + CE-24 Counterexample
# ---------------------------------------------------------------------------


class TestInv22ClosedIntervalYearOverlap:
    """INV-22: Exact closed-interval overlap equivalence and malformed-interval CE-24."""

    def test_well_formed_interval_overlap_equivalence(self) -> None:
        f0, f1, q0, q1, y = z3.Ints("f0 f1 q0 q1 y")
        overlap_formula = z3.And(f0 <= q1, q0 <= f1)
        exists_common_year = z3.Exists(
            [y],
            z3.And(f0 <= y, y <= f1, q0 <= y, y <= q1),
        )

        solver = z3.Solver()
        solver.add(f0 <= f1, q0 <= q1)
        solver.add(z3.Not(overlap_formula == exists_common_year))
        _prove_unsat(solver, "INV-22 closed-interval overlap equivalence")

    def test_ce24_malformed_interval_f0_gt_f1_breaks_equivalence(self) -> None:
        """CE-24: When f0 > f1, (f0 <= q1 and q0 <= f1) is True with NO common year."""
        f0, f1, q0, q1, y = z3.Ints("f0 f1 q0 q1 y")
        overlap_formula = z3.And(f0 <= q1, q0 <= f1)
        no_common_year = z3.ForAll(
            [y],
            z3.Not(z3.And(f0 <= y, y <= f1, q0 <= y, y <= q1)),
        )

        solver = z3.Solver()
        solver.add(
            f0 > f1,
            q0 <= q1,
            overlap_formula,
            no_common_year,
        )

        model = _synthesize_counterexample(solver, "CE-24 malformed interval f0 > f1")
        f0_v, f1_v = model[f0].as_long(), model[f1].as_long()
        q0_v, q1_v = model[q0].as_long(), model[q1].as_long()
        assert f0_v > f1_v
        assert q0_v <= q1_v
        assert f0_v <= q1_v and q0_v <= f1_v
        # Empty file interval [f0_v, f1_v] cannot share any integer year with [q0_v, q1_v]
        assert max(f0_v, q0_v) > min(f1_v, q1_v)


# ---------------------------------------------------------------------------
# INV-23: Disk-Space Gate Equivalence + CE-24 Zero-Byte Counterexample
# ---------------------------------------------------------------------------


class TestInv23DiskSpaceGateEquivalence:
    """INV-23: Planner vs worker disk-space gate equivalence and 0.1.4 contradiction."""

    def test_ce24_zero_byte_014_planner_contradicts_worker_gate(self) -> None:
        """0.1.4 planner approves while worker rejects when files > 0, size == 0, free <= 100MiB."""
        free, size, files_to_download = z3.Ints("free size files_to_download")
        unknown = z3.Bool("unknown")

        planner_014 = z3.Or(
            z3.And(size == 0, z3.Not(unknown)),
            free > size + DISK_BUFFER_BYTES,
        )
        worker_gate = free > size + DISK_BUFFER_BYTES

        solver = z3.Solver()
        solver.add(
            free >= 0,
            size == 0,
            files_to_download > 0,
            free <= DISK_BUFFER_BYTES,
            planner_014,
            z3.Not(worker_gate),
        )

        model = _synthesize_counterexample(solver, "CE-24 0.1.4 zero-byte disk gate contradiction")
        free_v = model[free].as_long()
        size_v = model[size].as_long()
        files_v = model[files_to_download].as_long()
        unk_v = z3.is_true(model[unknown])

        assert files_v > 0 and size_v == 0 and 0 <= free_v <= DISK_BUFFER_BYTES
        assert unk_v is False
        assert ((size_v == 0 and not unk_v) or free_v > size_v + DISK_BUFFER_BYTES) is True
        assert (free_v > size_v + DISK_BUFFER_BYTES) is False

    def test_015_planner_and_worker_disk_gates_are_strictly_equivalent(self) -> None:
        free, size, files_to_download = z3.Ints("free size files_to_download")

        planner_015 = z3.Or(
            files_to_download == 0,
            free > size + DISK_BUFFER_BYTES,
        )
        # Worker only checks disk space when there is at least one file to download
        worker_015 = z3.Implies(
            files_to_download > 0,
            free > size + DISK_BUFFER_BYTES,
        )

        solver = z3.Solver()
        solver.add(free >= 0, size >= 0, files_to_download >= 0)
        solver.add(z3.Not(planner_015 == worker_015))
        _prove_unsat(solver, "INV-23 0.1.5 planner/worker disk gate equivalence")

        # Also prove when files_to_download > 0, planner_015 <=> (free > size + 100 MiB)
        s_active = z3.Solver()
        s_active.add(free >= 0, size >= 0, files_to_download > 0)
        s_active.add(z3.Not(planner_015 == (free > size + DISK_BUFFER_BYTES)))
        _prove_unsat(s_active, "INV-23 0.1.5 active download strict gate equality")


# ---------------------------------------------------------------------------
# INV-25: Job State Machine Legal Transitions & Terminal Absorption
# ---------------------------------------------------------------------------

JobState, (
    ST_QUEUED,
    ST_RUNNING,
    ST_PAUSED,
    ST_COMPLETED,
    ST_COMPLETED_WITH_ERRORS,
    ST_FAILED,
    ST_CANCELLED,
) = z3.EnumSort(
    "JobState",
    [
        "queued",
        "running",
        "paused",
        "completed",
        "completed_with_errors",
        "failed",
        "cancelled",
    ],
)


def _is_terminal(state: z3.DatatypeRef) -> z3.BoolRef:
    return z3.Or(
        state == ST_COMPLETED,
        state == ST_COMPLETED_WITH_ERRORS,
        state == ST_FAILED,
        state == ST_CANCELLED,
    )


def _legal_job_transition(
    s: z3.DatatypeRef,
    has_wait: z3.BoolRef,
    has_file: z3.BoolRef,
    s_next: z3.DatatypeRef,
    has_wait_next: z3.BoolRef,
    has_file_next: z3.BoolRef,
) -> z3.BoolRef:
    """Encode the legal single-step transition relation of a cmipget background job.

    ``has_wait`` models ``waiting_for is not None`` and ``has_file`` models
    ``current_file is not None``.
    """
    clean_meta = z3.And(z3.Not(has_wait_next), z3.Not(has_file_next))

    from_queued = z3.And(
        s == ST_QUEUED,
        z3.Or(
            z3.And(s_next == ST_QUEUED, z3.Not(has_file_next)),
            z3.And(s_next == ST_RUNNING, z3.Not(has_wait_next)),
            z3.And(s_next == ST_PAUSED, clean_meta),
            z3.And(s_next == ST_CANCELLED, clean_meta),
            z3.And(s_next == ST_FAILED, clean_meta),
        ),
    )

    from_running = z3.And(
        s == ST_RUNNING,
        z3.Or(
            z3.And(
                s_next == ST_RUNNING,
                z3.Implies(has_wait_next, z3.Not(has_file_next)),
            ),
            z3.And(s_next == ST_PAUSED, clean_meta),
            z3.And(s_next == ST_COMPLETED, clean_meta),
            z3.And(s_next == ST_COMPLETED_WITH_ERRORS, clean_meta),
            z3.And(s_next == ST_FAILED, clean_meta),
            z3.And(s_next == ST_CANCELLED, clean_meta),
        ),
    )

    from_paused = z3.And(
        s == ST_PAUSED,
        z3.Or(
            z3.And(s_next == ST_PAUSED, clean_meta),
            z3.And(s_next == ST_QUEUED, z3.Not(has_file_next)),
            z3.And(s_next == ST_RUNNING, z3.Not(has_wait_next)),
            z3.And(s_next == ST_CANCELLED, clean_meta),
            z3.And(s_next == ST_FAILED, clean_meta),
        ),
    )

    # Terminal states are strictly absorbing (only identity stuttering is permitted).
    from_terminal = z3.And(
        _is_terminal(s),
        s_next == s,
        has_wait_next == has_wait,
        has_file_next == has_file,
    )

    return z3.Or(from_queued, from_running, from_paused, from_terminal)


class TestInv25JobStateMachine:
    """INV-25: Job state machine terminal absorption (BMC k=1..6) and metadata invariant."""

    @pytest.mark.parametrize("steps", [1, 2, 3, 4, 5, 6])
    def test_bmc_terminal_states_are_absorbing(self, steps: int) -> None:
        """For k = 1..6 steps, once any terminal state is entered, no path can leave it."""
        states = [z3.Const(f"s_{t}", JobState) for t in range(steps + 1)]
        waits = [z3.Bool(f"w_{t}") for t in range(steps + 1)]
        files = [z3.Bool(f"f_{t}") for t in range(steps + 1)]

        solver = z3.Solver()
        # Start from an arbitrary legal entry into a terminal state OR directly in a terminal state
        solver.add(_is_terminal(states[0]))
        for t in range(steps):
            solver.add(
                _legal_job_transition(
                    states[t], waits[t], files[t],
                    states[t + 1], waits[t + 1], files[t + 1],
                )
            )
        # Try to escape or mutate the terminal state at any later step
        solver.add(z3.Or(*[states[t] != states[0] for t in range(1, steps + 1)]))
        _prove_unsat(solver, f"INV-25 terminal absorption BMC (k={steps})")

    def test_terminal_clean_metadata_is_inductive_invariant(self) -> None:
        """Prove waiting_for is None and current_file is None inductively on terminal states."""
        s, s_next = z3.Consts("s s_next", JobState)
        w, w_next, f, f_next = z3.Bools("w w_next f f_next")

        # 1. Entry obligation: any transition from non-terminal into terminal clears both fields
        s_entry = z3.Solver()
        s_entry.add(
            z3.Not(_is_terminal(s)),
            _is_terminal(s_next),
            _legal_job_transition(s, w, f, s_next, w_next, f_next),
            z3.Or(w_next, f_next),
        )
        _prove_unsat(s_entry, "INV-25 terminal entry clears waiting_for & current_file")

        # 2. Inductive preservation: once terminal with clean metadata, every step preserves it
        s_ind = z3.Solver()
        s_ind.add(
            _is_terminal(s),
            z3.Not(w),
            z3.Not(f),
            _legal_job_transition(s, w, f, s_next, w_next, f_next),
            z3.Not(z3.And(_is_terminal(s_next), s_next == s, z3.Not(w_next), z3.Not(f_next))),
        )
        _prove_unsat(s_ind, "INV-25 terminal metadata inductive preservation")

    @pytest.mark.parametrize("steps", [1, 2, 3, 4, 5, 6])
    def test_bmc_from_queued_terminal_states_always_have_clean_metadata(self, steps: int) -> None:
        """End-to-end BMC from QUEUED: every reached terminal state has clean metadata & stays."""
        states = [z3.Const(f"q_s_{t}", JobState) for t in range(steps + 1)]
        waits = [z3.Bool(f"q_w_{t}") for t in range(steps + 1)]
        files = [z3.Bool(f"q_f_{t}") for t in range(steps + 1)]

        solver = z3.Solver()
        solver.add(states[0] == ST_QUEUED, z3.Not(waits[0]), z3.Not(files[0]))
        for t in range(steps):
            solver.add(
                _legal_job_transition(
                    states[t], waits[t], files[t],
                    states[t + 1], waits[t + 1], files[t + 1],
                )
            )

        bad_behaviors = []
        for t in range(steps + 1):
            bad_behaviors.append(z3.And(_is_terminal(states[t]), z3.Or(waits[t], files[t])))
            for later in range(t + 1, steps + 1):
                bad_behaviors.append(z3.And(_is_terminal(states[t]), states[later] != states[t]))
        solver.add(z3.Or(*bad_behaviors))
        _prove_unsat(solver, f"INV-25 queued->terminal BMC invariant (k={steps})")

    def test_non_vacuity_all_seven_states_are_reachable_from_queued(self) -> None:
        """Sanity check (SAT): every one of the 7 states is legally reachable within 3 steps."""
        all_states = (
            ST_QUEUED,
            ST_RUNNING,
            ST_PAUSED,
            ST_COMPLETED,
            ST_COMPLETED_WITH_ERRORS,
            ST_FAILED,
            ST_CANCELLED,
        )
        for target in all_states:
            states = [z3.Const(f"r_s_{t}", JobState) for t in range(4)]
            waits = [z3.Bool(f"r_w_{t}") for t in range(4)]
            files = [z3.Bool(f"r_f_{t}") for t in range(4)]
            solver = z3.Solver()
            solver.add(states[0] == ST_QUEUED, z3.Not(waits[0]), z3.Not(files[0]))
            for t in range(3):
                solver.add(
                    _legal_job_transition(
                        states[t], waits[t], files[t],
                        states[t + 1], waits[t + 1], files[t + 1],
                    )
                )
            solver.add(z3.Or(*[states[t] == target for t in range(4)]))
            _synthesize_counterexample(solver, f"INV-25 reachability of {target}")


# ---------------------------------------------------------------------------
# INV-28: ETA Domain Safety & Unknown-Size Consistency + CE-26 Counterexample
# ---------------------------------------------------------------------------


class TestInv28EtaDomainSafety:
    """INV-28: ETA positivity, no div-by-zero, unknown-size consistency, and CE-26."""

    def test_ce26_014_eta_returns_zero_while_unknown_size_file_downloading(self) -> None:
        """CE-26 (0.1.4): remaining = max(0, known_sum - finished) yields eta == 0."""
        known_sum, finished, speed = z3.Reals("known_sum finished speed")
        active_count = z3.Int("active_count")
        has_unknown_active = z3.Bool("has_unknown_active")

        remaining_014 = _z3_max(z3.RealVal(0), known_sum - finished)
        eta_014 = remaining_014 / speed

        solver = z3.Solver()
        solver.add(
            known_sum >= 0,
            finished >= 0,
            speed > 0,
            active_count >= 1,
            has_unknown_active,
            eta_014 == 0,
        )

        model = _synthesize_counterexample(solver, "CE-26 0.1.4 eta == 0 with unknown active file")
        ks = float(model[known_sum].as_fraction())
        fin = float(model[finished].as_fraction())
        spd = float(model[speed].as_fraction())
        assert model[active_count].as_long() >= 1
        assert z3.is_true(model[has_unknown_active])
        assert spd > 0.0
        assert max(0.0, ks - fin) / spd == 0.0

    def test_015_eta_domain_safety_and_unknown_size_consistency(self) -> None:
        known_sum, finished, speed, eta_val = z3.Reals("known_sum finished speed eta_val")
        active_count = z3.Int("active_count")
        has_unknown_active = z3.Bool("has_unknown_active")

        remaining = _z3_max(z3.RealVal(0), known_sum - finished)
        eta_is_none = z3.Or(
            has_unknown_active,
            active_count <= 0,
            speed <= 0,
            remaining <= 0,
        )

        solver = z3.Solver()
        solver.add(
            known_sum >= 0,
            finished >= 0,
            active_count >= 0,
            # When defined, eta_val * speed == remaining (no unconstrained division at speed == 0)
            z3.Implies(z3.Not(eta_is_none), eta_val * speed == remaining),
        )

        guarantees = z3.And(
            # 1. Never divides by zero: denominator is strictly positive whenever ETA is computed
            z3.Implies(z3.Not(eta_is_none), speed > 0),
            # 2. ETA is either None or strictly positive (> 0)
            z3.Or(eta_is_none, eta_val > 0),
            # 3. Never returns 0 (or any numeric value) while active unknown-size files remain
            z3.Implies(has_unknown_active, eta_is_none),
            # 4. Never returns a numeric value when no files are active
            z3.Implies(active_count == 0, eta_is_none),
        )
        solver.add(z3.Not(guarantees))
        _prove_unsat(solver, "INV-28 0.1.5 ETA domain safety & unknown-size consistency")


# ---------------------------------------------------------------------------
# INV-29: Supervisor Restart Bound
# ---------------------------------------------------------------------------


def _supervisor_step(
    restarts: z3.ArithRef,
    spawns: z3.ArithRef,
    running: z3.BoolRef,
    crashed_non_terminal: z3.BoolRef,
    restarts_next: z3.ArithRef,
    spawns_next: z3.ArithRef,
    running_next: z3.BoolRef,
) -> z3.BoolRef:
    """Single supervisor loop iteration after a spawned worker exits."""
    can_restart = z3.And(running, crashed_non_terminal, restarts < MAX_SUPERVISOR_RESTARTS)
    return z3.If(
        can_restart,
        z3.And(
            restarts_next == restarts + 1,
            spawns_next == spawns + 1,
            running_next,
        ),
        z3.And(
            restarts_next == restarts,
            spawns_next == spawns,
            z3.Not(running_next),
        ),
    )


class TestInv29SupervisorRestartBound:
    """INV-29: Inductive safety and <= 4 iteration termination of supervisor restarts."""

    def test_inductive_restart_and_spawn_bounds(self) -> None:
        r, sp, r_next, sp_next = z3.Ints("r sp r_next sp_next")
        run, run_next, crashed = z3.Bools("run run_next crashed")

        def inv(restarts: z3.ArithRef, spawns: z3.ArithRef) -> z3.BoolRef:
            return z3.And(
                restarts >= 0,
                restarts <= MAX_SUPERVISOR_RESTARTS,
                spawns == restarts + 1,
                spawns <= MAX_SUPERVISOR_RESTARTS + 1,
            )

        # Base case: initial spawn has restarts == 0, spawns == 1
        s_base = z3.Solver()
        s_base.add(r == 0, sp == 1, z3.Not(inv(r, sp)))
        _prove_unsat(s_base, "INV-29 inductive base case")

        # Inductive step: inv(r, sp) preserved under every transition
        s_step = z3.Solver()
        s_step.add(
            inv(r, sp),
            _supervisor_step(r, sp, run, crashed, r_next, sp_next, run_next),
            z3.Not(inv(r_next, sp_next)),
        )
        _prove_unsat(s_step, "INV-29 inductive step")

    def test_guaranteed_termination_within_four_iterations(self) -> None:
        """Prove universally that the supervisor MUST halt after at most 4 iterations."""
        max_iters = MAX_SUPERVISOR_RESTARTS + 1  # 4 iterations
        restarts = [z3.Int(f"r_{t}") for t in range(max_iters + 1)]
        spawns = [z3.Int(f"sp_{t}") for t in range(max_iters + 1)]
        running = [z3.Bool(f"run_{t}") for t in range(max_iters + 1)]
        crashed = [z3.Bool(f"crash_{t}") for t in range(max_iters)]

        solver = z3.Solver()
        solver.add(restarts[0] == 0, spawns[0] == 1, running[0])
        for t in range(max_iters):
            solver.add(
                _supervisor_step(
                    restarts[t], spawns[t], running[t], crashed[t],
                    restarts[t + 1], spawns[t + 1], running[t + 1],
                )
            )

        # Check all bounds across every step AND termination by iteration 4
        safety_and_termination = z3.And(
            z3.Not(running[max_iters]),
            *[
                z3.And(
                    restarts[t] >= 0,
                    restarts[t] <= MAX_SUPERVISOR_RESTARTS,
                    spawns[t] >= 1,
                    spawns[t] <= MAX_SUPERVISOR_RESTARTS + 1,
                )
                for t in range(max_iters + 1)
            ],
        )
        solver.add(z3.Not(safety_and_termination))
        _prove_unsat(solver, "INV-29 guaranteed termination in <= 4 iterations")

    def test_bound_tightness_worst_case_four_spawns_reachable(self) -> None:
        """Non-vacuity check (SAT): worst-case 3 restarts / 4 spawns halts at iteration 4."""
        max_iters = MAX_SUPERVISOR_RESTARTS + 1
        restarts = [z3.Int(f"w_r_{t}") for t in range(max_iters + 1)]
        spawns = [z3.Int(f"w_sp_{t}") for t in range(max_iters + 1)]
        running = [z3.Bool(f"w_run_{t}") for t in range(max_iters + 1)]
        crashed = [z3.Bool(f"w_crash_{t}") for t in range(max_iters)]

        solver = z3.Solver()
        solver.add(restarts[0] == 0, spawns[0] == 1, running[0])
        for t in range(max_iters):
            solver.add(
                _supervisor_step(
                    restarts[t], spawns[t], running[t], crashed[t],
                    restarts[t + 1], spawns[t + 1], running[t + 1],
                )
            )
        solver.add(
            restarts[max_iters] == MAX_SUPERVISOR_RESTARTS,
            spawns[max_iters] == MAX_SUPERVISOR_RESTARTS + 1,
            running[max_iters - 1],
            z3.Not(running[max_iters]),
        )

        model = _synthesize_counterexample(solver, "INV-29 worst-case 4 spawns reachability")
        assert model[restarts[max_iters]].as_long() == 3
        assert model[spawns[max_iters]].as_long() == 4
