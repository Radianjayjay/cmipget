# Formal invariant audit (0.1.5 working tree)

This is an evidence-based mapping of the previous 29 INV slots. Only slots with an
explicit label in the available artifacts are identified. CE numbers are not INV
numbers, and unidentified slots are not reconstructed from counterexample names.

| Slot | Invariant and proof artifact | Implementation correspondence | Known gap / counterexample status |
|---|---|---|---|
| INV-01 | Exact segment partition; boundary, induction and pairwise-disjointness proofs in `TestInv01SegmentPartitionExactness`. | `transfer/segmented.py::_ranges`; concrete boundary comparisons are in the proof class. | Valid only for the stated `S >= 2`, `2 <= C <= S` geometry; it does not cover degenerate inputs or I/O failures. |
| INV-02 | Range-map offset clamp and create/reload bounds in `TestInv02Inv03RangeFileBoundsAndOffsetSafety`. | `transfer/ranges.py::RangeFile.offset`, `_slow`, and constructor validation. | Concrete checks cover invalid indices and offset clamping after reopening a four-slot map. CE-03 is a 0.1.4 unchecked-write model, not a current bug. |
| INV-03 | Pairwise-disjoint 8-byte table slots in `TestInv02Inv03RangeFileBoundsAndOffsetSafety`. | `transfer/ranges.py::RangeFile._slow` and `save`. | A concrete check also compares the reopened map with the expected little-endian bytes. Short writes and filesystem failures are outside the proof. CE-04 is historical/mutant evidence. |
| INV-04 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-05 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-06 | Direct-write containment and disjointness in `TestInv06DisjointDirectWriteContainment`. | Segmented writer arithmetic; bounds are assumed from the segment layout. | No OS/I/O correspondence in `tests/formal`; pre-existing segment disjointness is an assumption, not proved from concurrent execution. |
| INV-07 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-08 | Byte conservation and CE-09/CE-10 models in `TestInv08ByteConservationLaw`. | Post-processing/result accounting, including `transfer/scheduler.py::_record_result`. | The conservation equation is definitional, not independent validation. CE-09/CE-10 target 0.1.4 formulas; CE-10 now has a segmented HTTP and SQLite regression in `tests/integration/test_transfer_accounting.py` and a ledger property in `tests/property/test_transfer_jobs_props.py`. |
| INV-09 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-10 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-11 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-12 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-13 | EWMA convex hull and strict weak ordering in `TestInv13EwmaConvexHullAndOrdering`. | `transfer/health.py::HostHealthTracker` (`alpha` validation, `record_success`, `rank_urls`). | Pure arithmetic/ordering model; penalties, unknown hosts, persistence and non-finite runtime inputs are outside it. CE-16 uses rejected `alpha > 1`, not a current accepted input. |
| INV-14 | Backoff monotonicity and bounds in `TestInv14BackoffMonotonicityAndBounds`; new production formula correspondence evaluates Z3 and `errors._retry_delay` at attempts 0–10 and Retry-After boundaries. | `transfer/errors.py::_retry_delay`; retry heap/deadline behavior in `transfer/scheduler.py`. Runtime tests now cover delayed deadline order and cancellation. | Attempts above 10, HTTP date parsing, wall-clock restart restoration and active-task cooperative cancellation are not proved symbolically. |
| INV-15 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-16 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-17 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-18 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-19 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-20 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-21 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-22 | Closed-interval year-overlap equivalence in `TestInv22ClosedIntervalYearOverlap`. | `discovery/semantics.py::file_overlaps_years`. | Well-formed integer intervals only. The malformed-interval CE-24 witness is a rejected/historical case, not evidence of a current defect. |
| INV-23 | Planner/worker disk-gate equivalence in `TestInv23DiskSpaceGateEquivalence`. | `core/space.py::_transfer_limits`, `planning/approval.py`, and `transfer/scheduler.py::_prepare`. | Uses a snapshot of free space and does not model external disk consumption. The zero-byte CE-24 model is explicitly 0.1.4 behavior. |
| INV-24 | **Unidentified.** | — | CE-24 references do not establish an INV-24 mapping. |
| INV-25 | Seven-state lifecycle, terminal metadata, bounded model checking and reachability in `TestInv25JobStateMachine`. | `jobs/manager.py` terminal finish/reconcile/cancel/retry and `jobs/worker.py::save` terminal absorption; `tests/stateful/test_job_lifecycle_stateful.py` checks disk/model agreement and terminal immutability. | Hand-built over-approximation, not an extracted production automaton; for example, it permits `paused -> queued` although current resume saves `running`. BMC through six steps is not unbounded transition-completeness proof. |
| INV-26 | **Unidentified.** | — | CE-26 belongs to the explicitly labelled INV-28 artifact; it does not identify INV-26. |
| INV-27 | **Unidentified.** | — | No reliable slot-labelled artifact was found. |
| INV-28 | ETA domain safety and unknown-size consistency in `TestInv28EtaDomainSafety`. | `jobs/recovery.py::_diagnose`; production property coverage is in `tests/property/test_discovery_validation_props.py`. | The model fixes completed bytes to zero and proves the domain policy, not general remaining-byte accounting or rate sampling. CE-26 is explicitly the 0.1.4 formula. |
| INV-29 | Initial spawn plus at most three restarts; induction, termination and tight witness in `TestInv29SupervisorRestartBound`. | `jobs/worker.py::main` (`for att in range(4)`); the former supervisor loop has moved there. Existing stateful tests check four spawns, sleeps `[1, 2, 4]`, terminal metadata, and cancellation. | Per-parent arithmetic only; spawn failures, signals and external process restarts are outside the Z3 model even though concrete tests cover selected sleep/cancel behavior. |

## Runtime models without a recoverable historical slot

These are deliberately **not** assigned to unidentified INV numbers:

- **Dispatch admission:** ready work is not blocked by future delayed work and active
  tasks remain within capacity. Concrete checks execute `_dispatch`; added checks
  cover deadline/index order, prompt cancellation while idle in backoff, and
  cancellation/finalization of active tasks when the dispatcher task itself is
  cancelled. An active cancellation event now interrupts blocked HTTP reads. Cleanup still depends on
  `run_one`; see the blocked response regression in `tests/integration/test_resume.py`.
- **Progress accounting:** replacing/clamping buckets preserves the exact accounted
  sum, and segment-bucket cleanup removes exactly its tracked contribution.
- **Journal interruption recovery:** recoverable states fold `active` into
  `received` exactly once, nonrecoverable states remain unchanged, and recovery is
  idempotent. Both the Z3 transition and repeated SQLite `_INTR` execution are
  checked. Retry-deadline restoration after a real process restart remains outside
  this model.

Counterexample tests in these files describe rejected alternative policies or
explicitly labelled historical versions. They must not be reported as current
production counterexamples without a separate failing production correspondence
check. This audit found no such new current-code counterexample.
