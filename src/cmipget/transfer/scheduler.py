from __future__ import annotations

import asyncio
import heapq
import inspect
import time
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path

import httpx

from cmipget.discovery.stac import ESGFStacClient
from cmipget.jobs.journal import Journal
from cmipget.jobs.recovery import repair_plan
from cmipget.models import (
    USER_AGENT,
    DownloadConfig,
    DownloadPlan,
    DownloadReport,
    FileDownloadResult,
    PlannedFile,
)
from cmipget.output.postprocess import (
    FileValidator,
    PostProcessor,
    resolve_validator,
    validate_netcdf_file,
)
from cmipget.planning.approval import transfer_blocker
from cmipget.transfer.bandwidth import _Budget, _Pacer, _pacer, _transfer
from cmipget.transfer.common import (
    FileCompleteCallback,
    ProgressCallback,
    _check_cancel,
    _emit_progress,
    _write_thread,
)
from cmipget.transfer.engine import _download_item
from cmipget.transfer.errors import InsufficientDiskSpaceError
from cmipget.transfer.health import HostHealthTracker, default_host_stats_path
from cmipget.transfer.retry import _retry_delay
from cmipget.validation.manifest import write_manifest


def _build_report(
    out_dir: Path,
    plan: DownloadPlan,
    started_at: str,
    results: list[FileDownloadResult],
) -> DownloadReport:
    finished_at = datetime.now(timezone.utc).isoformat()
    downloaded = sum(1 for r in results if r.status == "downloaded")
    skipped = sum(1 for r in results if r.status == "skipped")
    failed = sum(1 for r in results if r.status == "failed")
    total_downloaded = sum(r.bytes_downloaded for r in results)
    return DownloadReport(
        output_dir=str(out_dir),
        layout=plan.layout,
        started_at=started_at,
        finished_at=finished_at,
        total_files=len(plan.files),
        downloaded=downloaded,
        skipped=skipped,
        failed=failed,
        total_bytes_downloaded=total_downloaded,
        manifest_path=str(out_dir / "manifest.json"),
        results=results,
    )


class _Progress:
    def __init__(self, plan: DownloadPlan, on_progress: ProgressCallback | None):
        self.on_progress = on_progress
        self.total_files = len(plan.files)
        self.total_bytes = plan.total_bytes
        self.completed_files = 0
        self.active_file: str | None = None
        self.byte_buckets: dict[str, int] = {
            f.dest_path: (f.size_bytes or 0)
            for f in plan.files
            if f.status in ("skip_verified", "skip_local")
        }
        self.lock = asyncio.Lock()

        self.last_emit = 0.0
        self.task: asyncio.Task[None] | None = None
        self.segments: defaultdict[str, set[str]] = defaultdict(set)
        self.accounted = sum(self.byte_buckets.values())

    def set_bucket(self, key: str, val: int) -> None:
        if key not in self.byte_buckets and "#seg" in key:
            dest, _, idx = key.rpartition("#seg")
            if idx.isdecimal():
                self.segments[dest].add(key)
        self.accounted += max(0, val) - self.byte_buckets.get(key, 0)
        self.byte_buckets[key] = max(0, val)

    def add_bucket(self, key: str, delta: int) -> None:
        self.set_bucket(key, self.byte_buckets.get(key, 0) + delta)
        if (
            self.on_progress is not None
            and (time.monotonic() - self.last_emit) >= 0.5
            and (self.task is None or self.task.done())
        ):
            self.task = asyncio.create_task(self._throttled_progress())
            self.task.add_done_callback(lambda t: None if t.cancelled() else t.exception())

    def clear_seg_buckets(self, dest_key: str) -> None:
        for key in self.segments.pop(dest_key, ()):
            self.accounted -= self.byte_buckets.pop(key)

    async def _throttled_progress(self) -> None:
        async with self.lock:
            now = time.monotonic()
            if now - self.last_emit >= 0.5:
                await self._emit(now, self.active_file)

    async def _emit(self, now, filename):
        self.last_emit = now
        await _emit_progress(
            self.on_progress,
            self.completed_files,
            self.total_files,
            self.accounted,
            self.total_bytes,
            filename,
        )

    async def notify(self, filename, *, finished=False):
        async with self.lock:
            if finished:
                self.completed_files += 1
            else:
                self.active_file = filename
            await self._emit(time.monotonic(), filename)

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class _Snapshots:
    def __init__(self, plan, out_dir, health):
        self.plan = plan
        self.out_dir = out_dir
        self.health = health
        self.manifest_lock = asyncio.Lock()
        self.plan_index = {f.dest_path: f for f in self.plan.files}
        self.pending: list[FileDownloadResult] = []
        self.finished = 0
        self.next_snapshot = 1
        self.last_snapshot = 0.0

        self.last_health_save = time.monotonic()

    async def flush(self) -> list[FileDownloadResult]:
        if not self.pending:
            return []
        batch = self.pending
        await _write_thread(write_manifest, self.out_dir, self.plan, batch, self.plan_index)
        self.pending = []
        self.next_snapshot = max(2, self.finished * 2)
        self.last_snapshot = time.monotonic()
        return batch

    async def record(self, res, callback: FileCompleteCallback | None):
        # Notify only after the entire batch is visible in the durable manifest.
        batch = []
        async with self.manifest_lock:
            self.finished += 1
            if res.status in ("downloaded", "skipped"):
                self.pending.append(res)
            if (
                self.finished >= self.next_snapshot
                or self.finished == len(self.plan.files)
                or time.monotonic() - self.last_snapshot >= (1 if callback else 15)
                or (callback and (len(self.pending) >= 128 or res.status == "failed"))
            ):
                batch = await self.flush()
            if (
                self.health.persist_path is not None
                and res.status in ("downloaded", "failed")
                and (time.monotonic() - self.last_health_save) >= 15.0
            ):
                self.last_health_save = time.monotonic()
                await asyncio.to_thread(self.health.save)
        if callback is not None:
            if res.status == "failed":
                batch.append(res)
            for result in batch:
                maybe = callback(result)
                if inspect.isawaitable(maybe):
                    await maybe


async def _prepare(plan, cfg, validator):
    if plan.deferred_repair:
        checked = await asyncio.to_thread(repair_plan, plan.output_dir, plan.max_total_gb)
        if [(f.dest_path, f.sha256) for f in checked.files] != [
            (f.dest_path, f.sha256) for f in plan.files
        ]:
            raise ValueError("Repair queue changed. Inspect a new dry run.")
        plan = checked
    active_val = resolve_validator(
        validator=validator, validate_netcdf=cfg.validate_netcdf, validate_cmd=cfg.validate_cmd
    )
    blocker = transfer_blocker(plan)
    if blocker == "confirmation_required":
        raise ValueError("confirmation_required: " + plan.confirmation_reason())
    if blocker == "insufficient_disk_space":
        raise InsufficientDiskSpaceError(
            f"Insufficient free disk space in {plan.output_dir}: "
            f"need {plan.bytes_to_download} B, free {plan.free_disk_bytes} B"
        )

    check_kind = "external" if validator or cfg.validate_cmd else "netcdf"
    if active_val:
        plan = plan.model_copy(
            update={
                "files": [
                    f.model_copy(update={"pending_check": f.pending_check or check_kind})
                    for f in plan.files
                ]
            }
        )

    return plan, active_val, check_kind


def _ready_files(plan, deadlines, delayed):
    by_host: defaultdict[str, deque[int]] = defaultdict(deque)
    for i, item in enumerate(plan.files):
        by_host[HostHealthTracker._host(item.urls[0]) if item.urls else ""].append(i)
    groups = deque(by_host.values())
    # Round-robin across hosts without allocating a task for each waiting file.
    ready: deque[int] = deque()
    while groups:
        group = groups.popleft()
        i = group.popleft()
        if group:
            groups.append(group)
        deadline = deadlines.get(plan.files[i].dest_path)
        if deadline:
            heapq.heappush(delayed, (deadline, i))
        else:
            ready.append(i)

    return ready


async def _dispatch(ready, delayed, concurrency, run_one, cancel_event, on_backoff):
    active: set[asyncio.Task] = set()
    try:
        while active or ready or delayed:
            _check_cancel(cancel_event)
            while len(active) < concurrency:
                if delayed and delayed[0][0] <= time.time():
                    _, index = heapq.heappop(delayed)
                elif ready:
                    index = ready.popleft()
                else:
                    break
                active.add(asyncio.create_task(run_one(index)))
            delay = max(0.0, delayed[0][0] - time.time()) if delayed else None
            if active:
                done, _ = await asyncio.wait(
                    active,
                    timeout=delay if len(active) < concurrency else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    active.remove(task)
                    task.result()
            elif delay is not None:
                if on_backoff:
                    on_backoff(True)
                if cancel_event is None:
                    await asyncio.sleep(delay)
                else:
                    try:
                        await asyncio.wait_for(cancel_event.wait(), delay)
                    except asyncio.TimeoutError:
                        pass
                    _check_cancel(cancel_event)
                if on_backoff:
                    on_backoff(False)
    finally:
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)


def _record_result(journal, item, res, received, check_kind, post_processor, progress):
    if res.status != "failed":
        if item.pending_check == "external" and check_kind != "external":
            res.readability = "unavailable"
        elif res.readability == "ok":
            item.pending_check = None
        if post_processor and res.status == "downloaded":
            item.processed_path = res.dest_path
            item.size_bytes, item.sha256 = res.size_bytes, res.sha256
    res.bytes_downloaded = received
    size = item.size_bytes or res.size_bytes or 0
    if res.status == "skipped":
        progress.set_bucket(item.dest_path, size)
    if res.status == "downloaded":
        res.reused_bytes = max(0, size - received)
        res.wasted_bytes = max(0, received - size)
        if res.url_used and res.url_used in item.urls:
            item.urls = [res.url_used] + [u for u in item.urls if u != res.url_used]
    state = "VERIFIED" if res.sha256_verified else "COMPLETE"
    if res.readability == "unavailable":
        state = "CHECK_PENDING"
    if res.status == "failed":
        state = (
            "CORRUPT" if res.error_type in ("_ChecksumError", "_ReadabilityError") else "BLOCKED"
        )
    journal.mark(
        item,
        state,
        error=res.error_type,
        received=received,
        reused=res.reused_bytes,
        wasted=res.wasted_bytes,
        host=HostHealthTracker._host(res.url_used or ""),
    )
    journal.sample(completed=min(size, received) if res.status == "downloaded" else 0)


def _make_client(cfg):
    max_conns = min(64, max(cfg.concurrency * (cfg.segment_count if cfg.segmented else 1) + 4, 16))
    return httpx.AsyncClient(
        proxy=cfg.proxy,
        follow_redirects=True,
        timeout=httpx.Timeout(
            connect=cfg.connect_timeout,
            read=min(cfg.read_timeout, cfg.stall_seconds),
            write=30.0,
            pool=30.0,
        ),
        limits=httpx.Limits(max_connections=max_conns, max_keepalive_connections=max_conns),
        headers={"User-Agent": USER_AGENT},
    )


async def download_plan(
    plan: DownloadPlan,
    config: DownloadConfig | None = None,
    *,
    stac_client: ESGFStacClient | None = None,
    post_processor: PostProcessor | None = None,
    on_progress: ProgressCallback | None = None,
    on_file_complete: FileCompleteCallback | None = None,
    validator: FileValidator | None = None,
    cancel_event: asyncio.Event | None = None,
    http_client: httpx.AsyncClient | None = None,
    on_bytes: Callable[[int], None] | None = None,
    admission: asyncio.Event | None = None,
    on_backoff: Callable[[bool], None] | None = None,
) -> DownloadReport:
    """Execute a DownloadPlan concurrently with resume, checksums, and manifest output."""
    cfg = config or DownloadConfig()

    plan, active_val, check_kind = await _prepare(plan, cfg, validator)
    started_at = datetime.now(timezone.utc).isoformat()
    out_dir = Path(plan.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    pacer = _Pacer(cfg.rate_limit_kib) if cfg.rate_limit_kib else None

    stats_path = default_host_stats_path() if cfg.persist_host_stats else None
    health = HostHealthTracker(persist_path=stats_path)
    await asyncio.to_thread(health.load)

    async with AsyncExitStack() as stack:
        journal = Journal(out_dir, plan)
        stack.callback(journal.close)
        client = http_client
        if client is None:
            client = _make_client(cfg)
            stack.push_async_callback(client.aclose)
        snapshots = _Snapshots(plan, out_dir, health)
        stack.push_async_callback(asyncio.to_thread, health.save)
        stack.push_async_callback(snapshots.flush)
        progress = _Progress(plan, on_progress)
        stack.push_async_callback(progress.close)
        slots = asyncio.Semaphore(64)
        budgets: defaultdict[str, _Budget] = defaultdict(lambda: _Budget(slots))

        for host, deadline, reason in journal.db.execute("SELECT * FROM cooldowns"):
            budgets[host].until = time.monotonic() + deadline - time.time()
            budgets[host].reason = reason
        deadlines = dict(
            journal.db.execute("SELECT dest,retry FROM files WHERE state='RETRY_WAIT'")
        )
        delayed: list[tuple[float, int]] = []
        retries: dict[int, tuple[int, int, PlannedFile]] = {}
        results_by_index: dict[int, FileDownloadResult] = {}

        async def run_one(index: int):
            attempt, received, item = (
                retries.pop(index) if index in retries else (0, 0, plan.files[index].model_copy())
            )
            _pacer.set(pacer)
            _transfer.set((budgets, journal, item))
            last_update = time.monotonic()

            def record(key, n):
                nonlocal received, last_update
                received += n
                if on_bytes:
                    on_bytes(n)
                progress.add_bucket(key, n)
                if time.monotonic() - last_update >= 3:
                    last_update = time.monotonic()
                    with journal.db:
                        journal.db.execute(
                            "UPDATE files SET active=?,updated=? WHERE dest=?",
                            (received, time.time(), item.dest_path),
                        )
                journal.sample(n)

            if admission is not None:
                await admission.wait()
            _check_cancel(cancel_event)
            journal.mark(item, "DOWNLOADING", active=received)
            res = await attempt_one(item, record)
            if (
                res.status == "failed"
                and attempt < cfg.recovery_rounds
                and item.status == "download"
            ):
                deadline = time.time() + _retry_delay(attempt, res.retry_after)
                journal.mark(
                    item, "RETRY_WAIT", retry=deadline, error=res.error_type, active=received
                )
                retries[index] = (attempt + 1, received, item)
                heapq.heappush(delayed, (deadline, index))
            else:
                _record_result(journal, item, res, received, check_kind, post_processor, progress)
                await snapshots.record(res, on_file_complete)
                await progress.notify(item.filename, finished=True)
                results_by_index[index] = res

        async def attempt_one(item, record):
            _check_cancel(cancel_event)

            await progress.notify(item.filename)
            return await _download_item(
                client,
                out_dir,
                item,
                cfg,
                stac_client,
                post_processor,
                cancel_event,
                progress.set_bucket,
                record,
                progress.clear_seg_buckets,
                health=health,
                validator=(
                    None
                    if item.pending_check == "external" and check_kind != "external"
                    else active_val
                    or (validate_netcdf_file if item.pending_check == "netcdf" else None)
                ),
            )

        ready = _ready_files(plan, deadlines, delayed)
        await _dispatch(ready, delayed, cfg.concurrency, run_one, cancel_event, on_backoff)
        results = [results_by_index[i] for i in range(len(plan.files))]
        return _build_report(out_dir, plan, started_at, results)
