from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from cmipget.models import (
    DownloadConfig,
    PlannedFile,
)
from cmipget.transfer.bandwidth import _pacer, _transfer
from cmipget.transfer.common import (
    _assert_not_symlink,
    _check_cancel,
    _cleanup_segments,
    _write_thread,
)
from cmipget.transfer.errors import (
    _ChecksumError,
    _Cooling,
    _IfRangeMismatch,
    _RangeUnsupportedError,
    _StallError,
)
from cmipget.transfer.health import HostHealthTracker
from cmipget.transfer.retry import _failure
from cmipget.validation.checksum import compute_sha256

_CONTENT_RANGE_FULL_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


@asynccontextmanager
async def _connection(url, headers):
    ctx = _transfer.get()
    if ctx is None:
        yield
        return
    budgets, journal, item = ctx
    host = HostHealthTracker._host(url)
    budget = budgets[host]
    span = headers.get("Range", "full")
    key = (item.dest_path, host, span)
    try:
        async with budget.slot():
            with journal.db:
                journal.db.execute("INSERT OR REPLACE INTO streams VALUES(?,?,?)", key)
            try:
                yield key
            finally:
                with journal.db:
                    journal.db.execute(
                        "DELETE FROM progress WHERE dest=? AND host=? AND span=?", key
                    )
                    journal.db.execute(
                        "DELETE FROM streams WHERE dest=? AND host=? AND span=?", key
                    )
    except Exception as exc:
        kind, delay = _failure(exc)
        if delay and not isinstance(exc, _Cooling):
            with journal.db:
                journal.db.execute(
                    """INSERT INTO cooldowns VALUES(?,?,?)
                    ON CONFLICT(host) DO UPDATE SET deadline=max(deadline,excluded.deadline),
                    reason=excluded.reason""",
                    (host, time.time() + delay, kind),
                )
        journal.event(
            item,
            "request_failed",
            host=host,
            byte_range=headers.get("Range"),
            error_type=kind,
            retry_after=delay,
            limit=budget.limit,
        )
        raise


@asynccontextmanager
async def _response(client, url, headers, timeout):
    # A peer can drip headers forever without triggering the socket read timeout.
    request = client.build_request("GET", url, headers=headers)
    try:
        response = await asyncio.wait_for(client.send(request, stream=True), timeout)
    except asyncio.TimeoutError as exc:
        raise _StallError(f"No complete response headers in {timeout}s") from exc
    try:
        yield response
    finally:
        await response.aclose()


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
) -> tuple[int, int]:
    """Stream an HTTP response to target_path with stall detection. Returns (status, written)."""
    _assert_not_symlink(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    ctx = _transfer.get()
    pacer = _pacer.get()
    async with (
        _connection(url, headers) as stream,
        _response(client, url, headers, stall_seconds) as resp,
    ):
        if resp.status_code == 416:
            if require_206:
                raise _RangeUnsupportedError("HTTP 416 on segmented range request")
            return 416, 0
        resp.raise_for_status()
        if require_206 and resp.status_code == 200 and "If-Range" in headers:
            raise _IfRangeMismatch("Server ignored conditional range")
        if require_206 and resp.status_code != 206:
            raise _RangeUnsupportedError(f"Expected 206 Partial Content, got {resp.status_code}")

        if resp.status_code == 206 and expected_start is not None:
            cr = resp.headers.get("Content-Range", "").strip()
            m = _CONTENT_RANGE_FULL_RE.match(cr)
            cr_start = int(m.group(1)) if m else None
            cr_end = int(m.group(2)) if m else None
            bad_range = (
                m is None
                or cr_start != expected_start
                or (expected_total is not None and m.group(3) not in ("*", str(expected_total)))
                or (expected_end is not None and cr_end != expected_end)
            )
            if bad_range:
                if require_206:
                    raise _RangeUnsupportedError(f"Unexpected Content-Range: {cr!r}")
                raise RuntimeError(
                    f"Unexpected Content-Range {cr!r} for range {expected_start}-{expected_end}"
                )

        if append and resp.status_code != 206 and on_reset is not None:
            on_reset()

        if response_headers_out is not None:
            if etag := resp.headers.get("etag"):
                response_headers_out["etag"] = etag.strip()
            if lm := resp.headers.get("last-modified"):
                response_headers_out["last-modified"] = lm.strip()

        byte_cap = fallback_max_bytes if (append and resp.status_code != 206) else max_bytes
        mode = "ab" if (append and resp.status_code == 206) else "wb"
        win_start = time.monotonic()
        win_bytes = 0
        sample_start = win_start
        sampled = 0
        fh = target_path.open("r+b" if position is not None else mode)
        pending: list[bytes] = []
        buffered = 0
        last_checkpoint = 0

        def write(data):
            nonlocal last_checkpoint
            if fh.write(data) != len(data):
                raise OSError("Short write")
            if checkpoint and written - last_checkpoint >= 4 * 1024**2:
                fh.flush()
                checkpoint(written)
                last_checkpoint = written

        async def drain():
            nonlocal buffered
            if not pending:
                return
            data = pending[0] if len(pending) == 1 else b"".join(pending)
            pending.clear()
            buffered = 0
            await _write_thread(write, data)

        try:
            if position is not None:
                fh.seek(position)
            # Don't mistake a partially filled buffer for an idle connection.
            chunk_iter = resp.aiter_bytes()
            while True:
                try:
                    if sys.version_info >= (3, 11):
                        async with asyncio.timeout(stall_seconds):
                            chunk = await anext(chunk_iter)
                    else:
                        chunk = await asyncio.wait_for(anext(chunk_iter), timeout=stall_seconds)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    raise _StallError(
                        f"Transfer stalled with no data for {stall_seconds:.1f}s"
                    ) from exc

                _check_cancel(cancel_event)
                if not chunk:
                    continue
                n = len(chunk)
                if byte_cap is not None and written + n > byte_cap:
                    msg = f"Response exceeded expected {byte_cap} bytes for {target_path.name}"
                    raise _RangeUnsupportedError(msg) if require_206 else RuntimeError(msg)

                if pacer:
                    before = time.monotonic()
                    await pacer.consume(n)
                    win_start += time.monotonic() - before
                pending.append(chunk)
                buffered += n
                written += n
                win_bytes += n
                if on_bytes is not None:
                    on_bytes(n)

                now = time.monotonic()
                sample = stream and ctx and (now - sample_start >= 1 or sampled == 0)
                if buffered >= 256 * 1024 or len(pending) >= 64 or sample:
                    await drain()
                if stream and ctx and sample:
                    await _write_thread(fh.flush)
                    rate = (written - sampled) / max(now - sample_start, 0.001)
                    with ctx[1].db:
                        ctx[1].db.execute(
                            "INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?)",
                            (
                                *stream,
                                written,
                                rate if now - sample_start >= 0.1 else 0,
                                time.time(),
                            ),
                        )
                    if not pacer and now - sample_start >= 1:
                        ctx[0][stream[1]].observe(rate)
                    sample_start, sampled = now, written
                elapsed = now - win_start
                if elapsed >= stall_seconds:
                    if min_speed_bps > 0 and (win_bytes / elapsed) < min_speed_bps:
                        raise _StallError(
                            f"Transfer stalled at {win_bytes / elapsed:.0f} B/s "
                            f"(< {min_speed_bps} B/s over {elapsed:.1f}s)"
                        )
                    win_start = now
                    win_bytes = 0
        finally:
            try:
                await drain()
                if checkpoint:
                    await _write_thread(fh.flush)
                    checkpoint(fh.tell() - (position or 0))
            finally:
                fh.close()
        return resp.status_code, written


def _quarantine(part: Path, reason: str) -> None:
    ctx = _transfer.get()
    root = ctx[1].root if ctx else part.parent
    directory = root / ".cmipget" / "quarantine"
    for folder in (directory.parent, directory):
        _assert_not_symlink(folder)
        folder.mkdir(mode=0o700, exist_ok=True)
    _assert_not_symlink(part)
    target = directory / uuid.uuid4().hex
    target.mkdir(mode=0o700)
    info = dict(filename=part.name, reason=reason, size=part.stat().st_size, time=time.time())
    if ctx:
        _, journal, item = ctx
        info.update(dataset_id=item.dataset_id, expected_sha256=item.sha256)
    (target / "reason.json").write_text(json.dumps(info), encoding="utf8")
    part.rename(target / "payload.bad")
    if ctx:
        journal.event(item, "QUARANTINED", reason=reason, evidence=target.name)


async def _disk_digest(path: Path, cancel_event: asyncio.Event | None) -> str:
    stop = threading.Event()

    def read():
        return compute_sha256(
            path, cancelled=lambda: stop.is_set() or bool(cancel_event and cancel_event.is_set())
        )

    try:
        return await _write_thread(read, stop=stop)
    except asyncio.CancelledError:
        _check_cancel(cancel_event)
        raise


async def _download_single(
    client: httpx.AsyncClient,
    url: str,
    item: PlannedFile,
    dest: Path,
    config: DownloadConfig,
    cancel_event: asyncio.Event | None,
    set_bucket: Callable[[str, int], None] | None = None,
    add_bucket: Callable[[str, int], None] | None = None,
    if_range_cache: dict[str, str] | None = None,
) -> tuple[Path, int]:
    part = dest.with_name(dest.name + ".part")
    _assert_not_symlink(part)
    expected_size = item.size_bytes
    expected_sha = item.sha256.lower() if item.sha256 else None
    bkey = item.dest_path

    if not (config.verify_checksum and expected_sha):
        # A byte offset alone cannot identify the remote version after a restart.
        part.unlink(missing_ok=True)
        _cleanup_segments(dest)
    if part.is_file():
        existing = part.stat().st_size
        if expected_size is not None and existing > expected_size:
            _quarantine(part, "Oversized partial file")
            existing = 0
        elif expected_size is not None and existing == expected_size:
            if (
                not config.verify_checksum
                or not expected_sha
                or await _disk_digest(part, cancel_event) == expected_sha
            ):
                if set_bucket is not None:
                    set_bucket(bkey, existing)
                _cleanup_segments(dest)
                return part, 0
            _quarantine(part, "Complete partial failed SHA-256")
            existing = 0
    else:
        existing = 0

    if set_bucket is not None:
        set_bucket(bkey, existing)

    transferred = 0

    def _on_bytes(n: int) -> None:
        nonlocal transferred
        transferred += n
        if add_bucket is not None:
            add_bucket(bkey, n)

    def _on_reset() -> None:
        if set_bucket is not None:
            set_bucket(bkey, 0)

    headers: dict[str, str] = {}
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"
        if if_range_cache is not None and url in if_range_cache:
            headers["If-Range"] = if_range_cache[url]

    resp_hdrs: dict[str, str] = {}
    byte_limit = (
        expected_size - existing if (expected_size is not None and existing > 0) else expected_size
    )
    status, _ = await _stream_to_file(
        client,
        url,
        part,
        headers=headers,
        append=existing > 0,
        expected_start=existing if existing > 0 else None,
        expected_total=expected_size,
        min_speed_bps=config.min_speed_bps,
        stall_seconds=config.stall_seconds,
        cancel_event=cancel_event,
        max_bytes=byte_limit,
        fallback_max_bytes=expected_size,
        on_reset=_on_reset,
        response_headers_out=resp_hdrs,
        on_bytes=_on_bytes,
    )
    if if_range_cache is not None:
        validator = resp_hdrs.get("etag") or resp_hdrs.get("last-modified")
        if validator:
            if_range_cache[url] = validator

    if status == 416:
        part.unlink(missing_ok=True)
        _on_reset()
        status2, _ = await _stream_to_file(
            client,
            url,
            part,
            headers={},
            append=False,
            expected_start=None,
            min_speed_bps=config.min_speed_bps,
            stall_seconds=config.stall_seconds,
            cancel_event=cancel_event,
            max_bytes=expected_size,
            on_bytes=_on_bytes,
        )
        if status2 == 416:
            raise RuntimeError("HTTP 416 returned for un-ranged download request.")

    actual_size = part.stat().st_size
    if expected_size is not None and actual_size != expected_size:
        if actual_size > expected_size:
            _quarantine(part, "Size mismatch")
        raise RuntimeError(f"Size mismatch: got {actual_size} bytes, expected {expected_size}")

    if config.verify_checksum and expected_sha:
        actual_sha = await _disk_digest(part, cancel_event)
        if actual_sha != expected_sha:
            _quarantine(part, f"SHA-256 mismatch: {actual_sha}")
            raise _ChecksumError(f"SHA-256 mismatch: got {actual_sha}, expected {expected_sha}")
    _cleanup_segments(dest)
    return part, transferred
