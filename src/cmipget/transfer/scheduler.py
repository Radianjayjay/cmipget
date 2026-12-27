from __future__ import annotations

import asyncio
import heapq
import inspect
import time
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from contextlib import AsyncExitStack, suppress
from datetime import datetime, timezone
from pathlib import Path

import httpx

from cmipget import models as _m
from cmipget.core import security as _sec
from cmipget.discovery.nodes import build_pinned_client_kwargs
from cmipget.discovery.stac import ESGFStacClient
from cmipget.jobs.journal import Journal
from cmipget.jobs.recovery import repair_plan
from cmipget.output import postprocess as _pp
from cmipget.planning.approval import transfer_blocker
from cmipget.transfer import common as _c
from cmipget.transfer.accounting import _accounting, _ByteAccounting
from cmipget.transfer.bandwidth import _Budget, _Pacer, _pacer, _transfer
from cmipget.transfer.engine import _download_item
from cmipget.transfer.errors import (
    InsufficientDiskSpaceError,
    _is_permanent_failure,
    _retry_delay,
)
from cmipget.transfer.health import HostHealthTracker, default_host_stats_path
from cmipget.validation.manifest import write_manifest


class _Progress:
    def __init__(self, plan: _m.DownloadPlan, cb: _c.ProgressCallback | None):
        self.cb, self.total, self.tb = cb, len(plan.files), plan.total_bytes
        self.done, self.active, self.lock, self.last, self.task = 0, None, asyncio.Lock(), 0.0, None
        self.buckets = {
            f.dest_path: (f.size_bytes or 0)
            for f in plan.files if f.status in ("skip_verified", "skip_local")
        }
        self.segs: defaultdict[str, set[str]] = defaultdict(set)
        self.accounted = sum(self.buckets.values())
    def set_bucket(self, key: str, val: int) -> None:
        if key not in self.buckets and "#seg" in key:
            dest, _, idx = key.rpartition("#seg")
            if idx.isdecimal():
                self.segs[dest].add(key)
        cl = max(0, val)
        self.accounted += cl - self.buckets.get(key, 0)
        self.buckets[key] = cl
    def add_bucket(self, key: str, delta: int) -> None:
        self.set_bucket(key, self.buckets.get(key, 0) + delta)
        if self.cb and time.monotonic() - self.last >= 0.5 and (not self.task or self.task.done()):
            self.task = asyncio.create_task(self._throttled())
            self.task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
    def clear_seg_buckets(self, dest_key: str) -> None:
        for k in self.segs.pop(dest_key, ()):
            self.accounted -= self.buckets.pop(k)
    async def _emit(self, name: str | None) -> None:
        if not self.cb:
            return
        try:
            r = self.cb(self.done, self.total, self.accounted, self.tb, name)
            if inspect.isawaitable(r):
                await r
        except asyncio.CancelledError:
            raise
        except Exception:
            return
    async def _throttled(self) -> None:
        async with self.lock:
            if (now := time.monotonic()) - self.last >= 0.5:
                self.last = now
                await self._emit(self.active)
    async def notify(
        self, filename: str, *, finished: bool = False, succeeded: bool = True
    ) -> None:
        async with self.lock:
            if finished and succeeded:
                self.done += 1
            elif not finished:
                self.active = filename
            self.last = time.monotonic()
            await self._emit(filename)
    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

class _Snapshots:
    def __init__(self, plan: _m.DownloadPlan, out_dir: Path, health: HostHealthTracker):
        self.plan, self.out_dir, self.health = plan, out_dir, health
        self.lock, self.index = asyncio.Lock(), {f.dest_path: f for f in plan.files}
        self.pending: list[_m.FileDownloadResult] = []
        self.finished, self.nxt, self.last, self.last_h = 0, 1, 0.0, time.monotonic()
    async def flush(self) -> list[_m.FileDownloadResult]:
        if not self.pending:
            return []
        batch = self.pending
        await _c._write_thread(write_manifest, self.out_dir, self.plan, batch, self.index)
        self.pending, self.nxt, self.last = [], max(2, self.finished * 2), time.monotonic()
        return batch
    async def record(self, res: _m.FileDownloadResult, cb: _c.FileCompleteCallback | None) -> None:
        batch: list[_m.FileDownloadResult] = []
        async with self.lock:
            self.finished += 1
            if res.status in ("downloaded", "skipped"):
                self.pending.append(res)
            now = time.monotonic()
            if (self.finished >= self.nxt or self.finished == len(self.plan.files)
                    or now - self.last >= (1 if cb else 15)
                    or (cb and (len(self.pending) >= 128 or res.status == "failed"))):
                batch = await self.flush()
            if (self.health.persist_path and res.status in ("downloaded", "failed")
                    and now - self.last_h >= 15.0):
                self.last_h = now
                await asyncio.to_thread(self.health.save)
        if cb is not None:
            if res.status == "failed":
                batch.append(res)
            for r in batch:
                if inspect.isawaitable(maybe := cb(r)):
                    await maybe

async def _prepare(plan: _m.DownloadPlan, cfg: _m.DownloadConfig, val: _pp.FileValidator | None):
    if plan.deferred_repair:
        chk = await asyncio.to_thread(repair_plan, plan.output_dir, plan.max_total_gb)
        if [(f.dest_path, f.sha256) for f in chk.files] != [
            (f.dest_path, f.sha256) for f in plan.files
        ]:
            raise ValueError("Repair queue changed. Inspect a new dry run.")
        plan = chk
    active_val = _pp.resolve_validator(
        validator=val, validate_netcdf=cfg.validate_netcdf, validate_cmd=cfg.validate_cmd
    )
    if (blocker := transfer_blocker(plan)) == "confirmation_required":
        raise ValueError("confirmation_required: " + plan.confirmation_reason())
    if blocker == "insufficient_disk_space":
        raise InsufficientDiskSpaceError(
            f"Insufficient free disk space in {plan.output_dir}: "
            f"need {plan.bytes_to_download} B, free {plan.free_disk_bytes} B"
        )
    ck = "external" if val or cfg.validate_cmd else "netcdf"
    if active_val:
        plan = plan.model_copy(update={"files": [
            f.model_copy(update={"pending_check": f.pending_check or ck}) for f in plan.files
        ]})
    return plan, active_val, ck

async def _wait_admission(adm: asyncio.Event, cancel: asyncio.Event | None) -> None:
    if adm.is_set():
        return
    if cancel is None:
        return await adm.wait()
    tasks = (asyncio.create_task(adm.wait()), asyncio.create_task(cancel.wait()))
    try:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

async def _dispatch(ready, delayed, conc, run_one, cancel, on_backoff) -> None:
    active: set[asyncio.Task] = set()
    stop = asyncio.create_task(cancel.wait()) if cancel is not None else None
    try:
        while active or ready or delayed:
            _c._check_cancel(cancel)
            while len(active) < conc:
                if delayed and delayed[0][0] <= time.time():
                    _, idx = heapq.heappop(delayed)
                elif ready:
                    idx = ready.popleft()
                else:
                    break
                active.add(asyncio.create_task(run_one(idx)))
            delay = max(0.0, delayed[0][0] - time.time()) if delayed else None
            if active:
                done, _ = await asyncio.wait(
                    active | {stop} if stop else active,
                    timeout=delay if len(active) < conc else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                done.discard(stop)
                for t in done:
                    active.remove(t)
                    t.result()
            elif delay is not None:
                if on_backoff:
                    on_backoff(True)
                try:
                    if cancel is None:
                        await asyncio.sleep(delay)
                    else:
                        with suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(cancel.wait(), delay)
                        _c._check_cancel(cancel)
                finally:
                    if on_backoff:
                        on_backoff(False)
    finally:
        if stop:
            active.add(stop)
        for t in active:
            t.cancel()
        await asyncio.gather(*active, return_exceptions=True)

def _record_result(
    journal, item, res, received, ck, pp, progress, accounting: _ByteAccounting | None = None
) -> None:
    wire_size = item.size_bytes
    if res.status != "failed":
        if item.pending_check == "external" and ck != "external":
            res.readability = "unavailable"
        elif res.readability == "ok":
            item.pending_check = None
        if pp and res.status == "downloaded":
            item.processed_path = res.dest_path
            item.size_bytes = res.size_bytes
            item.sha256 = res.sha256
    if accounting is not None:
        received = accounting.received
        res.reused_bytes, res.wasted_bytes = accounting.reused, accounting.wasted
    res.bytes_downloaded = received
    size = wire_size if wire_size is not None else (res.size_bytes or 0)
    if res.status == "skipped":
        progress.set_bucket(item.dest_path, size)
    if res.status == "downloaded":
        if accounting is None:
            res.reused_bytes = max(0, size - received)
            res.wasted_bytes = max(0, received - size)
        if res.url_used and res.url_used in item.urls:
            item.urls = [res.url_used] + [u for u in item.urls if u != res.url_used]
    state = (
        ("CORRUPT" if res.error_type in ("_ChecksumError", "_ReadabilityError") else "BLOCKED")
        if res.status == "failed" else (
            "CHECK_PENDING" if res.readability == "unavailable"
            else ("VERIFIED" if res.sha256_verified else "COMPLETE")
        )
    )
    journal.mark(
        item, state, error=res.error_type, received=received, reused=res.reused_bytes,
        wasted=res.wasted_bytes, host=HostHealthTracker._host(res.url_used or ""),
    )
    effective = received - res.wasted_bytes
    journal.sample(completed=min(size, effective) if res.status == "downloaded" else 0)

def _allowed_private_origins(plan: _m.DownloadPlan | None) -> tuple[str, ...]:
    if plan is None:
        return ()
    origins: dict[str, None] = {
        o: None for raw in plan.allowed_private_origins if (o := _sec.origin_str(raw)) is not None
    }
    for f in plan.files:
        for u in f.urls:
            if (o := _sec.url_origin(u)) is not None and _sec.is_loopback_host(o[1]):
                if (ostr := _sec.origin_str(u)) is not None:
                    origins[ostr] = None
    return tuple(origins)


def _make_client(
    cfg: _m.DownloadConfig, *, allowed_private_origins: Sequence[str] = ()
) -> httpx.AsyncClient:
    mc = min(64, max(cfg.concurrency * (cfg.segment_count if cfg.segmented else 1) + 4, 16))
    limits = httpx.Limits(max_connections=mc, max_keepalive_connections=mc)
    return httpx.AsyncClient(
        follow_redirects=True, headers={"User-Agent": _m.USER_AGENT},
        timeout=httpx.Timeout(
            connect=cfg.connect_timeout, read=min(cfg.read_timeout, cfg.stall_seconds),
            write=30.0, pool=30.0,
        ),
        **build_pinned_client_kwargs(
            cfg.proxy, limits=limits, allowed_private_origins=allowed_private_origins
        ),
    )

async def download_plan(
    plan: _m.DownloadPlan, config: _m.DownloadConfig | None = None, *,
    stac_client: ESGFStacClient | None = None, post_processor: _pp.PostProcessor | None = None,
    on_progress: _c.ProgressCallback | None = None,
    on_file_complete: _c.FileCompleteCallback | None = None,
    validator: _pp.FileValidator | None = None, cancel_event: asyncio.Event | None = None,
    http_client: httpx.AsyncClient | None = None, on_bytes: Callable[[int], None] | None = None,
    admission: asyncio.Event | None = None, on_backoff: Callable[[bool], None] | None = None,
) -> _m.DownloadReport:
    cfg = config or _m.DownloadConfig()
    plan, active_val, ck = await _prepare(plan, cfg, validator)
    started_at, out_dir = datetime.now(timezone.utc).isoformat(), Path(plan.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    pacer = _Pacer(cfg.rate_limit_kib) if cfg.rate_limit_kib else None
    health = HostHealthTracker(
        persist_path=default_host_stats_path() if cfg.persist_host_stats else None
    )
    await asyncio.to_thread(health.load)
    async with AsyncExitStack() as stack:
        journal = Journal(out_dir, plan)
        stack.callback(journal.close)
        priv_origins = _allowed_private_origins(plan)
        client = http_client or (
            _make_client(cfg, allowed_private_origins=priv_origins)
            if priv_origins
            else _make_client(cfg)
        )
        if http_client is None:
            stack.push_async_callback(client.aclose)
        snapshots, progress = _Snapshots(plan, out_dir, health), _Progress(plan, on_progress)
        for fn in ((asyncio.to_thread, health.save), (snapshots.flush,), (progress.close,)):
            stack.push_async_callback(*fn)
        slots = asyncio.Semaphore(64)
        budgets: defaultdict[str, _Budget] = defaultdict(lambda: _Budget(slots))
        for host, dl, reason in journal.db.execute("SELECT * FROM cooldowns"):
            budgets[host].until, budgets[host].reason = time.monotonic() + dl - time.time(), reason
            budgets[host].limit = 1
        deadlines = dict(journal.db.execute(
            "SELECT dest,retry FROM files WHERE state='RETRY_WAIT'"
        ))
        delayed: list[tuple[float, int]] = []
        retries: dict[int, tuple[int, int, _m.PlannedFile, _ByteAccounting]] = {}
        cool_waits: dict[int, tuple[int, float]] = {}
        cooling_deferrals = 0
        results_by_idx: dict[int, _m.FileDownloadResult] = {}

        async def run_one(idx: int) -> None:
            nonlocal cooling_deferrals
            att, rec, item, accounting = retries.pop(
                idx, (0, 0, plan.files[idx].model_copy(), _ByteAccounting())
            )
            _pacer.set(pacer)
            _transfer.set((budgets, journal, item))
            _accounting.set(accounting)
            last_upd = time.monotonic()
            def record(key: str, n: int) -> None:
                nonlocal rec, last_upd
                rec += n
                if on_bytes:
                    on_bytes(n)
                progress.add_bucket(key, n)
                if time.monotonic() - last_upd >= 3:
                    last_upd = time.monotonic()
                    with journal.db:
                        journal.db.execute(
                            "UPDATE files SET active=?,updated=? WHERE dest=?",
                            (rec, time.time(), item.dest_path),
                        )
                journal.sample(n)
            if admission is not None:
                await _wait_admission(admission, cancel_event)
            _c._check_cancel(cancel_event)
            journal.mark(item, "DOWNLOADING", active=rec)
            await progress.notify(item.filename)
            fb_v = _pp.validate_netcdf_file if item.pending_check == "netcdf" else None
            val = (
                None if item.pending_check == "external" and ck != "external"
                else active_val or fb_v
            )
            res = await _download_item(
                client, out_dir, item, cfg, stac_client, post_processor, cancel_event,
                progress.set_bucket, record, progress.clear_seg_buckets,
                health=health, validator=val,
            )
            delay: float | None = None
            cooled_defer = False
            if res.status == "failed" and item.status == "download":
                retry_after = res.retry_after
                short_429 = (
                    res.error_type == "HTTP_429" and 0 <= retry_after <= 30 and cfg.max_retries > 0
                )
                if res.cooled_only and (cfg.recovery_rounds > 0 or short_429):
                    c_cnt, c_tot = cool_waits.get(idx, (0, 0.0))
                    max_cool = max(cfg.recovery_rounds * 3, 6)
                    if c_cnt < max_cool and c_tot < 21600.0:
                        delay = max(0.25, min(retry_after or 1.0, 300.0))
                        cool_waits[idx] = (c_cnt + 1, c_tot + delay)
                        cooling_deferrals += 1
                        cooled_defer = True
                if delay is None and res.error_type == "HTTP_429":
                    # The last response can come from the slowest mirror. Each
                    # host still enforces its own deadline on entry to slot().
                    hosts = [budgets[health._host(url)] for url in item.urls]
                    if hosts and all(
                        host.reason == "HTTP_429" and host.until > time.monotonic()
                        for host in hosts
                    ):
                        earliest = min(host.until for host in hosts)
                        retry_after = max(0.0, earliest - time.monotonic())
                    if 0 <= retry_after <= 30 and att < cfg.max_retries:
                        delay = retry_after
                if (
                    delay is None
                    and att < cfg.recovery_rounds
                    and not _is_permanent_failure(res.error_type)
                ):
                    delay = _retry_delay(att, retry_after)
            if delay is not None:
                dl = time.time() + delay
                journal.mark(item, "RETRY_WAIT", retry=dl, error=res.error_type, active=rec)
                next_att = att if cooled_defer else att + 1
                retries[idx] = (next_att, rec, item, accounting)
                heapq.heappush(delayed, (dl, idx))
            else:
                _record_result(
                    journal, item, res, rec, ck, post_processor, progress, accounting
                )
                await snapshots.record(res, on_file_complete)
                await progress.notify(
                    item.filename, finished=True, succeeded=res.status != "failed"
                )
                results_by_idx[idx] = res

        by_host: defaultdict[str, deque[int]] = defaultdict(deque)
        for i, item in enumerate(plan.files):
            by_host[HostHealthTracker._host(item.urls[0]) if item.urls else ""].append(i)
        groups, ready = deque(by_host.values()), deque()
        while groups:
            g = groups.popleft()
            i = g.popleft()
            if g:
                groups.append(g)
            if dl := deadlines.get(plan.files[i].dest_path):
                heapq.heappush(delayed, (dl, i))
            else:
                ready.append(i)
        await _dispatch(ready, delayed, cfg.concurrency, run_one, cancel_event, on_backoff)
        results = [results_by_idx[i] for i in range(len(plan.files))]
        return _m.DownloadReport(
            output_dir=str(out_dir), layout=plan.layout, started_at=started_at,
            finished_at=datetime.now(timezone.utc).isoformat(), total_files=len(plan.files),
            downloaded=sum(r.status == "downloaded" for r in results),
            skipped=sum(r.status == "skipped" for r in results),
            failed=sum(r.status == "failed" for r in results),
            request_failures=dict(journal.request_failures), retry_waits=journal.retry_waits,
            cooling_deferrals=cooling_deferrals,
            total_bytes_downloaded=sum(r.bytes_downloaded for r in results),
            manifest_path=str(out_dir / "manifest.json"), results=results,
        )
