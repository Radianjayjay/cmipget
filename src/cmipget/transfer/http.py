from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from cmipget.models import DownloadConfig, PlannedFile
from cmipget.transfer import common as _c
from cmipget.transfer import errors as _e
from cmipget.transfer.accounting import _current
from cmipget.transfer.bandwidth import _pacer, _transfer
from cmipget.transfer.health import HostHealthTracker
from cmipget.validation.checksum import compute_sha256

_CR_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_DRAIN_BYTES = 1024 * 1024


def _save_etag(cache: dict[str, str] | None, url: str, hdrs: dict[str, str]) -> None:
    if cache is None:
        return
    etag = (hdrs.get("etag") or "").strip()
    if etag and not etag.startswith(("W/", "w/")):
        cache[url] = etag
    elif lm := (hdrs.get("last-modified") or "").strip():
        cache[url] = lm


def _verify_sha(part: Path, exp_sha: str | None, actual: str) -> None:
    if exp_sha and actual != exp_sha:
        _quarantine(part, f"SHA-256 mismatch: {actual}")
        raise _e._ChecksumError(f"SHA-256 mismatch: got {actual}, expected {exp_sha}")


@asynccontextmanager
async def _connection(url: str, headers: dict[str, str]):
    if (ctx := _transfer.get()) is None:
        yield
        return
    budgets, journal, item = ctx
    host = HostHealthTracker._host(url)
    budget, key = budgets[host], (item.dest_path, host, headers.get("Range", "full"))
    try:
        async with budget.slot():
            with journal.db:
                journal.db.execute("INSERT OR REPLACE INTO streams VALUES(?,?,?)", key)
            try:
                yield key
            finally:
                with journal.db:
                    for t in ("progress", "streams"):
                        journal.db.execute(
                            f"DELETE FROM {t} WHERE dest=? AND host=? AND span=?", key
                        )
    except Exception as exc:
        kind, delay = _e._failure(exc)
        eff = max(delay, budget.until - time.monotonic())
        if eff > 0 and not isinstance(exc, _e._Cooling):
            with journal.db:
                journal.db.execute(
                    "INSERT INTO cooldowns VALUES(?,?,?) ON CONFLICT(host) DO UPDATE "
                    "SET deadline=max(deadline,excluded.deadline), reason=excluded.reason",
                    (host, time.time() + eff, kind),
                )
        journal.event(
            item,
            "cooldown_blocked" if isinstance(exc, _e._Cooling) else "request_failed",
            host=host,
            byte_range=headers.get("Range"),
            error_type=kind,
            retry_after=delay,
            limit=budget.limit,
        )
        raise


@asynccontextmanager
async def _response(client: httpx.AsyncClient, url: str, headers: dict[str, str], timeout: float):
    try:
        resp = await asyncio.wait_for(
            client.send(client.build_request("GET", url, headers=headers), stream=True), timeout
        )
    except asyncio.TimeoutError as exc:
        raise _e._StallError(f"No complete response headers in {timeout}s") from exc
    try:
        yield resp
    finally:
        await resp.aclose()


async def _stream_to_file(
    client: httpx.AsyncClient,
    url: str,
    target_path: Path,
    *,
    headers: dict[str, str],
    append: bool,
    expected_start: int | None,
    min_speed_bps: int,
    stall_seconds: float,
    cancel_event: asyncio.Event | None,
    require_206: bool = False,
    expected_end: int | None = None,
    expected_total: int | None = None,
    max_bytes: int | None = None,
    fallback_max_bytes: int | None = None,
    on_reset: Callable[[], None] | None = None,
    response_headers_out: dict[str, str] | None = None,
    on_bytes: Callable[[int], None] | None = None,
    position: int | None = None,
    checkpoint: Callable[[int], None] | None = None,
    accounting_key: object | None = None,
) -> tuple[int, int]:
    _c._assert_not_symlink(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    written, ctx, pacer = 0, _transfer.get(), _pacer.get()
    accounting = _current()
    key = target_path if accounting_key is None else accounting_key
    async with (
        _connection(url, headers) as stream,
        _response(client, url, headers, stall_seconds) as resp,
    ):
        if resp.status_code == 416:
            if require_206:
                raise _e._RangeUnsupportedError("HTTP 416 on segmented range request")
            return 416, 0
        resp.raise_for_status()
        if require_206 and resp.status_code != 206:
            if resp.status_code == 200 and "If-Range" in headers:
                raise _e._IfRangeMismatch("Server ignored conditional range")
            raise _e._RangeUnsupportedError(f"Expected 206 Partial Content, got {resp.status_code}")
        if resp.status_code == 206 and expected_start is not None:
            cr = resp.headers.get("Content-Range", "").strip()
            m = _CR_RE.match(cr)
            if (
                m is None
                or int(m[1]) != expected_start
                or (expected_total is not None and m[3] not in ("*", str(expected_total)))
                or (expected_end is not None and int(m[2]) != expected_end)
            ):
                raise (_e._RangeUnsupportedError if require_206 else RuntimeError)(
                    f"Unexpected Content-Range: {cr!r}"
                )
        if append and resp.status_code != 206 and on_reset:
            on_reset()
        if response_headers_out is not None:
            for h in ("etag", "last-modified"):
                if val := resp.headers.get(h):
                    response_headers_out[h] = val.strip()
        cap = fallback_max_bytes if (append and resp.status_code != 206) else max_bytes
        mode = (
            "r+b"
            if position is not None
            else ("ab" if append and resp.status_code == 206 else "wb")
        )
        win_start = sample_start = time.monotonic()
        win_bytes = sampled = buffered = 0
        if accounting and mode == "wb":
            accounting.discard(key)
        seeked, pending, fh = False, [], target_path.open(mode, buffering=0)

        def write(data: bytes) -> None:
            view, off = memoryview(data), 0
            while off < len(view):
                if not (nw := fh.write(view[off:])):
                    raise OSError("Short write")
                off += nw

        async def drain() -> None:
            nonlocal buffered, written
            if not pending:
                return
            data = pending[0] if len(pending) == 1 else b"".join(pending)
            pending.clear()
            nb, buffered = buffered, 0
            await _c._write_thread(write, data)
            written += nb
            if on_bytes:
                on_bytes(nb)
            if checkpoint:
                checkpoint(written)

        async def finish_io() -> None:
            if seeked or position is None:
                await drain()
                if checkpoint and (delta := fh.tell() - (position or 0)) > 0:
                    checkpoint(delta)

        try:
            if position is not None:
                fh.seek(position)
                seeked = True
            it = resp.aiter_bytes()
            while True:
                try:
                    chunk = await asyncio.wait_for(anext(it), timeout=stall_seconds)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    raise _e._StallError(f"Transfer stalled for {stall_seconds:.1f}s") from exc
                if not chunk:
                    _c._check_cancel(cancel_event)
                    continue
                n = len(chunk)
                if accounting:
                    accounting.receive(key, n)
                if cap is not None and written + buffered + n > cap:
                    if accounting:
                        accounting.reject(key, n)
                    raise (_e._RangeUnsupportedError if require_206 else RuntimeError)(
                        f"Response exceeded expected {cap} bytes for {target_path.name}"
                    )
                # Keep a validated chunk available to finish_io during a pause,
                # including cancellation while the bandwidth limiter sleeps.
                pending.append(chunk)
                buffered += n
                _c._check_cancel(cancel_event)
                if pacer:
                    t_p = time.monotonic()
                    await pacer.consume(n)
                    win_start += time.monotonic() - t_p
                win_bytes += n
                now = time.monotonic()
                sample = bool(stream and ctx and (now - sample_start >= 1 or sampled == 0))
                if buffered >= _DRAIN_BYTES or len(pending) >= 64 or sample:
                    await drain()
                if sample:
                    dt = now - sample_start
                    rate = (written - sampled) / max(dt, 0.001)
                    with ctx[1].db:
                        ctx[1].db.execute(
                            "INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?)",
                            (*stream, written, rate if dt >= 0.1 else 0, time.time()),
                        )
                    if not pacer and dt >= 1:
                        ctx[0][stream[1]].observe(rate)
                    sample_start, sampled = now, written
                if (el := now - win_start) >= stall_seconds:
                    if min_speed_bps > 0 and (win_bytes / el) < min_speed_bps:
                        raise _e._StallError(f"Stalled at {win_bytes / el:.0f} B/s")
                    win_start, win_bytes = now, 0
        finally:
            try:
                task = asyncio.create_task(finish_io())
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                task.result()
            finally:
                fh.close()
        return resp.status_code, written


def _quarantine(part: Path, reason: str) -> None:
    ctx = _transfer.get()
    qdir = (ctx[1].root if ctx else part.parent) / ".cmipget" / "quarantine"
    for d in (qdir.parent, qdir):
        _c._assert_not_symlink(d)
        d.mkdir(mode=0o700, exist_ok=True)
    _c._assert_not_symlink(part)
    target = qdir / uuid.uuid4().hex
    target.mkdir(mode=0o700)
    info = dict(filename=part.name, reason=reason, size=part.stat().st_size, time=time.time())
    if ctx:
        info.update(dataset_id=ctx[2].dataset_id, expected_sha256=ctx[2].sha256)
    (target / "reason.json").write_text(json.dumps(info), encoding="utf8")
    part.rename(target / "payload.bad")
    if accounting := _current():
        accounting.discard_path(part)
    if ctx:
        ctx[1].event(ctx[2], "QUARANTINED", reason=reason, evidence=target.name)


async def _disk_digest(path: Path, cancel_event: asyncio.Event | None) -> str:
    stop = threading.Event()
    cancelled = lambda: stop.is_set() or bool(cancel_event and cancel_event.is_set())  # noqa: E731
    try:
        return await _c._write_thread(lambda: compute_sha256(path, cancelled=cancelled), stop=stop)
    except asyncio.CancelledError:
        _c._check_cancel(cancel_event)
        raise


async def _download_single(
    client: httpx.AsyncClient,
    url: str,
    item: PlannedFile,
    dest: Path,
    cfg: DownloadConfig,
    cancel_event: asyncio.Event | None,
    set_bucket: Callable[[str, int], None] | None = None,
    add_bucket: Callable[[str, int], None] | None = None,
    if_range: dict[str, str] | None = None,
    *,
    close_conn: bool = False,
) -> tuple[Path, int]:
    part = dest.with_name(dest.name + ".part")
    _c._assert_not_symlink(part)
    accounting = _current()
    exp_sz, bkey = item.size_bytes, item.dest_path
    exp_sha = item.sha256.lower() if (cfg.verify_checksum and item.sha256) else None
    if not exp_sha:
        if accounting:
            accounting.discard_path(part)
        part.unlink(missing_ok=True)
        _c._cleanup_segments(dest)
    existing = part.stat().st_size if part.is_file() else 0
    if accounting:
        accounting.observe(part, existing)
    if existing and exp_sz is not None:
        if existing > exp_sz:
            _quarantine(part, "Oversized partial file")
            existing = 0
        elif existing == exp_sz:
            if not exp_sha or await _disk_digest(part, cancel_event) == exp_sha:
                if set_bucket:
                    set_bucket(bkey, existing)
                _c._cleanup_segments(dest)
                return part, 0
            _quarantine(part, "Complete partial failed SHA-256")
            existing = 0
    if set_bucket:
        set_bucket(bkey, existing)
    transferred, resp_hdrs = 0, {}

    def on_b(n: int) -> None:
        nonlocal transferred
        transferred += n
        if add_bucket:
            add_bucket(bkey, n)

    on_rst = (lambda: set_bucket(bkey, 0)) if set_bucket else None

    async def run(hdrs: dict[str, str], *, resume: bool) -> int:
        cap = exp_sz - existing if (exp_sz is not None and resume) else exp_sz
        return (
            await _stream_to_file(
                client,
                url,
                part,
                headers=hdrs,
                append=resume,
                expected_start=existing if resume else None,
                expected_total=exp_sz,
                min_speed_bps=cfg.min_speed_bps,
                stall_seconds=cfg.stall_seconds,
                cancel_event=cancel_event,
                max_bytes=cap,
                fallback_max_bytes=exp_sz,
                on_reset=on_rst if resume else None,
                response_headers_out=resp_hdrs if (resume or if_range is not None) else None,
                on_bytes=on_b,
            )
        )[0]

    hdrs: dict[str, str] = {"Connection": "close"} if close_conn else {}
    if existing > 0:
        hdrs["Range"] = f"bytes={existing}-"
        if if_range and url in if_range:
            hdrs["If-Range"] = if_range[url]
    status = await run(hdrs, resume=existing > 0)
    _save_etag(if_range, url, resp_hdrs)
    if status == 416:
        if (
            exp_sz is None
            and exp_sha
            and part.is_file()
            and await _disk_digest(part, cancel_event) == exp_sha
        ):
            _c._cleanup_segments(dest)
            return part, transferred
        if accounting:
            accounting.discard_path(part)
        part.unlink(missing_ok=True)
        if on_rst:
            on_rst()
        if await run({"Connection": "close"} if close_conn else {}, resume=False) == 416:
            raise RuntimeError("HTTP 416 returned for un-ranged download request.")
    if exp_sz is not None and (actual := part.stat().st_size) != exp_sz:
        if actual > exp_sz:
            _quarantine(part, "Size mismatch")
        raise RuntimeError(f"Size mismatch: got {actual} bytes, expected {exp_sz}")
    if exp_sha:
        _verify_sha(part, exp_sha, await _disk_digest(part, cancel_event))
    _c._cleanup_segments(dest)
    return part, transferred
