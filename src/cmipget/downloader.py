from __future__ import annotations

import asyncio
import glob
import hashlib
import inspect
import json
import os
import re
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, TypeVar

import httpx

from cmipget.models import (
    USER_AGENT,
    DownloadConfig,
    DownloadPlan,
    DownloadReport,
    FileDownloadResult,
    PlannedFile,
    ValidationOutcome,
)
from cmipget.planner import compute_sha256, write_manifest
from cmipget.postprocess import (
    FileValidator,
    PostProcessor,
    resolve_validator,
    validate_netcdf_file,
)
from cmipget.recovery import Journal, fingerprint, repair_plan
from cmipget.sources import (
    HostHealthTracker,
    default_host_stats_path,
    lookup_solr_replicas,
    sanitize_download_urls,
)
from cmipget.stac import ESGFStacClient

T = TypeVar("T")


async def _write_thread(func: Callable[..., T], *args: Any) -> T:
    # A cancelled waiter must not release the directory lease before the writer stops.
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        raise


ProgressCallback = Callable[
    [int, int, int, int, str | None],
    None | Awaitable[None],
]
FileCompleteCallback = Callable[[FileDownloadResult], None | Awaitable[None]]

_BLOCK_SIZE = 64 * 1024**2
_RANGE_PROBE_RE = re.compile(r"^bytes 0-0/(\d+|\*)$")
_CONTENT_RANGE_FULL_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


class InsufficientDiskSpaceError(RuntimeError):
    """Raised when free disk space is below planned download size."""


class _StallError(RuntimeError):
    """Raised when transfer throughput drops below min_speed_bps for stall_seconds."""


class _ChecksumError(RuntimeError):
    """Raised when SHA-256 verification fails."""


class _CancelledError(RuntimeError):
    """Raised when a download run is cancelled."""


class _RangeUnsupportedError(RuntimeError):
    """Raised when server ignores Range header (200 instead of 206)."""


class _SegmentFailedError(RuntimeError):
    """Raised when segmented downloads exhausted per-segment retries."""


class _ReadabilityError(RuntimeError):
    """Raised when optional readability validation rejects a file."""


async def _gather_or_cancel(coros: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    """Run coroutines concurrently, cancelling siblings if any raises or is cancelled."""
    tasks = [asyncio.create_task(c) for c in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _emit_progress(
    cb: ProgressCallback | None,
    completed: int,
    total: int,
    bytes_done: int,
    total_bytes: int,
    current_file: str | None,
) -> None:
    if cb is None:
        return
    try:
        res = cb(completed, total, bytes_done, total_bytes, current_file)
        if inspect.isawaitable(res):
            await res
    except asyncio.CancelledError:
        raise
    except Exception:
        return


def _check_cancel(cancel_event: asyncio.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _CancelledError("Download cancelled.")


def _assert_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to operate on symlink path: {path}")


def _is_non_retryable_http(exc: Exception) -> bool:
    if isinstance(exc, _Cooling):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return (400 <= code < 500 and code != 408) or bool(_failure(exc)[1])
    return False


def _failure(exc):
    cause = exc.__cause__ if isinstance(exc, _SegmentFailedError) else exc
    if isinstance(cause, _Cooling):
        return cause.args
    if isinstance(cause, httpx.ConnectError) and "certificate" in str(cause).lower():
        return "TLS_CERTIFICATE", 0
    if isinstance(cause, httpx.HTTPStatusError):
        code = cause.response.status_code
        value = cause.response.headers.get("Retry-After", "")
        delay = 0.0
        if value:
            try:
                delay = (
                    int(value)
                    if value.isdigit()
                    else parsedate_to_datetime(value).timestamp() - time.time()
                )
            except (ValueError, TypeError, OverflowError):
                pass
        return f"HTTP_{code}", min(86400, max(0, delay))
    return type(cause).__name__ if cause else "NoReplica", 0


class _Budget:
    def __init__(self):
        self.condition = asyncio.Condition()
        self.limit = 4
        self.active = 0
        self.success = 0
        self.until = 0.0
        self.reason = ""
        self.failures = 0

    @asynccontextmanager
    async def slot(self):
        async with self.condition:
            await self.condition.wait_for(lambda: self.active < self.limit)
            if self.until > time.monotonic():
                raise _Cooling(self.reason, self.until - time.monotonic())
            self.active += 1
        try:
            yield
        except Exception as exc:
            kind, delay = _failure(exc)
            if kind not in ("HTTP_404", "HTTP_416") and isinstance(
                exc, (httpx.HTTPError, _StallError)
            ):
                self.limit = max(1, self.limit // 2)
                self.success = 0
                self.failures += 1
                if (
                    kind == "HTTP_429"
                    or delay
                    or (
                        self.failures >= 3
                        and kind
                        in (
                            "HTTP_502",
                            "HTTP_503",
                            "HTTP_504",
                            "ConnectTimeout",
                            "ConnectError",
                            "TLS_CERTIFICATE",
                        )
                    )
                ):
                    self.reason = kind
                    self.until = max(self.until, time.monotonic() + (delay or 60))
            raise
        else:
            self.failures = 0
            self.success += 1
            if self.success >= self.limit:
                self.limit = min(16, self.limit + 1)
                self.success = 0
        finally:
            async with self.condition:
                self.active -= 1
                self.condition.notify_all()


class _Cooling(RuntimeError):
    pass


_transfer: ContextVar = ContextVar("transfer", default=None)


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
                yield
            finally:
                with journal.db:
                    journal.db.execute(
                        "DELETE FROM streams WHERE dest=? AND host=? AND span=?", key
                    )
    except Exception as exc:
        kind, delay = _failure(exc)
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
) -> tuple[int, int]:
    """Stream an HTTP response to target_path with stall detection. Returns (status, written)."""
    _assert_not_symlink(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    async with _connection(url, headers), _response(client, url, headers, stall_seconds) as resp:
        if resp.status_code == 416:
            if require_206:
                raise _RangeUnsupportedError("HTTP 416 on segmented range request")
            return 416, 0
        resp.raise_for_status()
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
        fh = target_path.open(mode)
        try:
            # Don't mistake a partially filled buffer for an idle connection.
            chunk_iter = resp.aiter_bytes()
            while True:
                try:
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

                await _write_thread(fh.write, chunk)
                written += n
                win_bytes += n
                if on_bytes is not None:
                    on_bytes(n)

                now = time.monotonic()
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
                or await asyncio.to_thread(compute_sha256, part) == expected_sha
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
        actual_sha = await asyncio.to_thread(compute_sha256, part)
        if actual_sha != expected_sha:
            _quarantine(part, f"SHA-256 mismatch: {actual_sha}")
            raise _ChecksumError(f"SHA-256 mismatch: got {actual_sha}, expected {expected_sha}")
    _cleanup_segments(dest)
    return part, transferred


async def _probe_range(
    client: httpx.AsyncClient,
    url: str,
    expected_size: int,
    *,
    require_exact_size: bool = False,
    timeout: float = 30,
) -> bool:
    try:
        return await asyncio.wait_for(
            _range_response(client, url, expected_size, require_exact_size=require_exact_size),
            timeout,
        )
    except asyncio.TimeoutError:
        return False


async def _range_response(
    client: httpx.AsyncClient,
    url: str,
    expected_size: int,
    *,
    require_exact_size: bool = False,
) -> bool:
    try:
        headers = {"Range": "bytes=0-0"}
        async with _connection(url, headers), client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            if resp.status_code != 206:
                return False
            cr = resp.headers.get("Content-Range", "").strip()
            m = _RANGE_PROBE_RE.match(cr)
            if not m:
                return False
            count = 0
            async for chunk in resp.aiter_bytes(chunk_size=2):
                count += len(chunk)
                if count > 1:
                    return False
            if count != 1:
                return False
            total_str = m.group(1)
            if total_str == "*":
                return not require_exact_size
            return int(total_str) == expected_size
    except Exception:
        return False


def _cleanup_segments(dest: Path) -> None:
    for p in dest.parent.glob(f"{glob.escape(dest.name)}.part.*.seg"):
        p.unlink(missing_ok=True)


def _merge_and_hash_segments(seg_paths: list[Path], part: Path) -> tuple[int, str]:
    _assert_not_symlink(part)
    hasher = hashlib.sha256()
    total_written = 0
    with part.open("wb") as out_fh:
        for seg_path in seg_paths:
            with seg_path.open("rb") as in_fh:
                while chunk := in_fh.read(1024 * 1024):
                    out_fh.write(chunk)
                    hasher.update(chunk)
                    total_written += len(chunk)
            seg_path.unlink(missing_ok=True)
    return total_written, hasher.hexdigest()


async def _download_segmented(
    client: httpx.AsyncClient,
    urls: str | list[str],
    item: PlannedFile,
    dest: Path,
    config: DownloadConfig,
    cancel_event: asyncio.Event | None,
    set_bucket: Callable[[str, int], None] | None = None,
    add_bucket: Callable[[str, int], None] | None = None,
    clear_segments_buckets: Callable[[str], None] | None = None,
    if_range_cache: dict[str, str] | None = None,
    *,
    already_probed: bool = False,
    health: HostHealthTracker | None = None,
) -> tuple[Path, int, list[str]]:
    url_list = [urls] if isinstance(urls, str) else list(urls)
    primary_url = url_list[0]
    expected_size = item.size_bytes
    n = config.segment_count
    resuming = any(dest.parent.glob(f"{glob.escape(dest.name)}.part.*.seg"))
    if (
        expected_size is None
        or expected_size < max(n, 2)
        or (
            not resuming
            and not already_probed
            and not await _probe_range(
                client, primary_url, expected_size, timeout=config.stall_seconds
            )
        )
    ):
        part, net_b = await _download_single(
            client,
            primary_url,
            item,
            dest,
            config,
            cancel_event,
            set_bucket,
            add_bucket,
            if_range_cache,
        )
        return part, net_b, [primary_url]

    n = max(n, min(65536, (expected_size + _BLOCK_SIZE - 1) // _BLOCK_SIZE))
    seg_size = expected_size // n
    ranges = [
        (i * seg_size, expected_size - 1 if i == n - 1 else (i + 1) * seg_size - 1)
        for i in range(n)
    ]
    per_seg_min = (
        min(config.min_speed_bps, max(1024, config.min_speed_bps // config.segment_count))
        if config.min_speed_bps > 0
        else 0
    )
    expected_sha = item.sha256.lower() if item.sha256 else None
    is_multi = len(url_list) > 1
    transferred = 0
    used_mirrors: list[str] = []

    # Reuse on-disk segment boundaries when segment_count changed between runs;
    # a crashed run may leave only some .seg files, so rebuild the old tiling.
    saved = sorted(
        (int(m.group(1)), int(m.group(2)))
        for p in dest.parent.glob(f"{glob.escape(dest.name)}.part.*.seg")
        if (m := re.fullmatch(rf"{re.escape(dest.name)}\.part\.(\d+)-(\d+)\.seg", p.name))
    )
    if saved and not set(saved) <= set(ranges):
        # Old layouts had 2..16 segments. Never allocate from an untrusted filename.
        for count in range(2, min(16, expected_size) + 1):
            width = expected_size // count
            old = [
                (i * width, expected_size - 1 if i == count - 1 else (i + 1) * width - 1)
                for i in range(count)
            ]
            if set(saved) <= set(old):
                ranges = old
                break
        else:
            _cleanup_segments(dest)

    async def fetch_segment(idx: int, start: int, end: int, mirror_pos: int) -> Path:
        seg_path = dest.with_name(f"{dest.name}.part.{start}-{end}.seg")
        _assert_not_symlink(seg_path)
        bkey = f"{item.dest_path}#seg{idx}"
        target_len = end - start + 1
        last_err: Exception | None = None
        total_attempts = config.max_retries + len(url_list) if is_multi else config.max_retries + 1
        prev_url: str | None = None
        tried: set[str] = set()
        seg_headers: dict[str, str] = {}
        seg_resp_hdrs: dict[str, str] = {}

        for attempt in range(total_attempts):
            _check_cancel(cancel_event)
            seg_url = url_list[mirror_pos % len(url_list)]
            tried.add(seg_url)
            if prev_url is not None and seg_url != prev_url:
                if not (config.verify_checksum and expected_sha):
                    seg_path.unlink(missing_ok=True)
                seg_headers.pop("If-Range", None)
                if set_bucket is not None:
                    set_bucket(bkey, 0)
            prev_url = seg_url

            cur = seg_path.stat().st_size if seg_path.is_file() else 0
            if cur == target_len:
                if set_bucket is not None:
                    set_bucket(bkey, cur)
                return seg_path
            if cur > target_len:
                seg_path.unlink(missing_ok=True)
                cur = 0
            if set_bucket is not None:
                set_bucket(bkey, cur)
            if cur > 0 and if_range_cache is not None and seg_url in if_range_cache:
                seg_headers["If-Range"] = if_range_cache[seg_url]

            seg_bytes = 0
            t0 = time.monotonic()

            def _on_seg_bytes(nb: int, k: str = bkey) -> None:
                nonlocal transferred, seg_bytes
                transferred += nb
                seg_bytes += nb
                if add_bucket is not None:
                    add_bucket(k, nb)

            try:
                seg_resp_hdrs.clear()
                await _stream_to_file(
                    client,
                    seg_url,
                    seg_path,
                    headers={**seg_headers, "Range": f"bytes={start + cur}-{end}"},
                    append=cur > 0,
                    expected_start=start + cur,
                    expected_end=end,
                    expected_total=expected_size,
                    max_bytes=target_len - cur,
                    min_speed_bps=per_seg_min,
                    stall_seconds=config.stall_seconds,
                    cancel_event=cancel_event,
                    require_206=True,
                    on_bytes=_on_seg_bytes,
                    response_headers_out=seg_resp_hdrs,
                )
                if if_range_cache is not None:
                    validator = seg_resp_hdrs.get("etag") or seg_resp_hdrs.get("last-modified")
                    if validator:
                        if_range_cache[seg_url] = validator
                if seg_path.stat().st_size == target_len:
                    if health is not None and seg_bytes > 0:
                        health.record_success(seg_url, seg_bytes, max(time.monotonic() - t0, 1e-6))
                    if seg_url not in used_mirrors:
                        used_mirrors.append(seg_url)
                    return seg_path
                raise RuntimeError(
                    f"Segment {idx} incomplete: {seg_path.stat().st_size}/{target_len}"
                )
            except (_CancelledError, asyncio.CancelledError):
                raise
            except _RangeUnsupportedError as exc:
                if not is_multi:
                    raise
                last_err = exc
                if health is not None:
                    health.record_failure(seg_url, hard=False)
                mirror_pos += 1
            except Exception as exc:
                last_err = exc
                if if_range_cache is not None:
                    validator = seg_resp_hdrs.get("etag") or seg_resp_hdrs.get("last-modified")
                    if validator:
                        if_range_cache[seg_url] = validator
                if health is not None and _failure(exc)[0] != "HTTP_404":
                    health.record_failure(seg_url, hard=_is_hard_host_error(exc))
                if _is_non_retryable_http(exc) and (not is_multi or len(tried) >= len(url_list)):
                    raise
                mirror_pos += 1
                if not is_multi or url_list[mirror_pos % len(url_list)] in tried:
                    if attempt + 1 < total_attempts:
                        await asyncio.sleep(min(0.5 * (2**attempt), 4.0))
        raise _SegmentFailedError(
            f"Segment {idx} failed: {type(last_err).__name__}: {last_err}"
        ) from last_err

    try:
        queue = iter(enumerate(ranges))
        seg_paths = [dest.with_name(f"{dest.name}.part.{a}-{b}.seg") for a, b in ranges]

        async def worker(mirror):
            for i, (a, b) in queue:
                await fetch_segment(i, a, b, mirror)

        await _gather_or_cancel(worker(i) for i in range(min(config.segment_count, len(ranges))))
    except _RangeUnsupportedError:
        if resuming:
            raise
        _cleanup_segments(dest)
        if clear_segments_buckets is not None:
            clear_segments_buckets(item.dest_path)
        part, net_b = await _download_single(
            client,
            primary_url,
            item,
            dest,
            config,
            cancel_event,
            set_bucket,
            add_bucket,
            if_range_cache,
        )
        return part, net_b, [primary_url]

    part = dest.with_name(dest.name + ".part")
    total_written, actual_sha = await _write_thread(_merge_and_hash_segments, seg_paths, part)
    _cleanup_segments(dest)
    if total_written != expected_size:
        _quarantine(part, "Merged size mismatch")
        raise RuntimeError(f"Merged size mismatch: got {total_written}, expected {expected_size}")

    if config.verify_checksum and expected_sha and actual_sha != expected_sha:
        _quarantine(part, f"SHA-256 mismatch: {actual_sha}")
        raise _ChecksumError(f"SHA-256 mismatch: got {actual_sha}, expected {expected_sha}")
    return part, transferred, used_mirrors or [primary_url]


def _is_hard_host_error(exc: Exception) -> bool:
    """Return True for host-wide outages (ConnectError/Timeout/403), NOT per-file 404."""
    for err in (exc, exc.__cause__):
        if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout)):
            return True
        if isinstance(err, httpx.HTTPStatusError) and err.response.status_code == 403:
            return True
    return False


async def _download_item(
    client: httpx.AsyncClient,
    out_dir: Path,
    item: PlannedFile,
    config: DownloadConfig,
    stac_client: ESGFStacClient | None,
    post_processor: PostProcessor | None,
    cancel_event: asyncio.Event | None,
    set_bucket: Callable[[str, int], None] | None,
    add_bucket: Callable[[str, int], None] | None,
    clear_segments_buckets: Callable[[str], None] | None,
    health: HostHealthTracker | None = None,
    validator: FileValidator | None = None,
) -> FileDownloadResult:
    dest = Path(item.dest_path)
    if not dest.resolve().is_relative_to(out_dir.resolve()):
        raise ValueError(f"Planned destination escapes output_dir: {item.dest_path}")
    _assert_not_symlink(dest)

    if (
        item.status == "download"
        and config.verify_checksum
        and item.sha256
        and not post_processor
        and not item.processed_path
        and dest.is_file()
        and (item.size_bytes is None or dest.stat().st_size == item.size_bytes)
    ):
        before = fingerprint(dest, item.sha256)
        if await asyncio.to_thread(compute_sha256, dest) == item.sha256.lower():
            item = item.model_copy(update={"status": "skip_verified"})
            item._verified = before
    if item.status in ("skip_verified", "skip_local"):
        pooled = item.status == "skip_local"
        path = Path(item.local_source_path) if pooled and item.local_source_path else dest
        if item.processed_path:
            path = Path(item.processed_path)
            if not path.resolve().is_relative_to(out_dir.resolve()):
                raise ValueError("Processed output escapes output directory")
        check = None
        error = None
        if path.is_symlink() or not path.is_file():
            error = "Previously matched file is missing or symlinked"
        elif item.size_bytes is not None and path.stat().st_size != item.size_bytes:
            error = "Previously matched file changed size"
        elif (
            config.verify_checksum
            and item.sha256
            and item._verified != fingerprint(path, item.sha256)
        ):
            if await asyncio.to_thread(compute_sha256, path) != item.sha256.lower():
                error = "Previously matched file changed checksum"
        if not error and validator:
            v = await asyncio.to_thread(validator, path, item.variable_id)
            if inspect.isawaitable(v):
                v = await v
            check = v.status
            if check == "corrupt":
                error = v.detail or "Existing file failed validation"
        return FileDownloadResult(
            filename=path.name,
            dest_path=str(path),
            planned_dest_path=item.dest_path,
            status="failed" if error else "skipped",
            readability=check,
            error=error,
            error_type=("_ReadabilityError" if check == "corrupt" else "LocalFileChanged")
            if error
            else None,
            size_bytes=item.size_bytes,
            sha256=item.sha256,
            sha256_verified=bool(not error and config.verify_checksum and item.sha256),
            source="local_pool" if pooled else "local_reuse",
            url_used=path.resolve().as_uri() if pooled else None,
        )

    urls, _ = sanitize_download_urls(list(item.urls), filename=item.filename, allow_private=True)
    use_segmented = (
        config.segmented
        and config.verify_checksum
        and bool(item.sha256)
        and not dest.with_name(dest.name + ".part").is_file()
        and item.size_bytes is not None
        and item.size_bytes >= max(config.segment_min_bytes, config.segment_count)
        and config.segment_count >= 2
    )
    last_err: Exception | None = None
    last_url_tried: str | None = None
    if_range_cache: dict[str, str] = {}

    def _reset_item_buckets() -> None:
        if clear_segments_buckets is not None:
            clear_segments_buckets(item.dest_path)
        if set_bucket is not None:
            set_bucket(item.dest_path, 0)

    async def _validate_and_commit(part: Path) -> ValidationOutcome | None:
        outcome: ValidationOutcome | None = None
        if ctx := _transfer.get():
            _, journal, current = ctx
            journal.mark(current, "VERIFYING")
        if validator is not None:
            if inspect.iscoroutinefunction(validator):
                vres = await validator(part, item.variable_id)
            else:
                raw_res = await asyncio.to_thread(validator, part, item.variable_id)
                vres = await raw_res if inspect.isawaitable(raw_res) else raw_res
            outcome = vres.status
            if outcome == "corrupt":
                _quarantine(part, "Readability check failed")
                raise _ReadabilityError(
                    f"Readability validation failed: {vres.detail or 'corrupt'}"
                )
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, dest)
        return outcome

    async def lookup_more_replicas(seen: set[str]) -> list[str]:
        extra: list[str] = []
        if ctx := _transfer.get():
            _, journal, current = ctx
            journal.mark(current, "REFRESHING")
        if config.fallback_node_lookup and stac_client is not None:
            try:
                stac_urls = await stac_client.lookup_replica_urls(
                    item.project,
                    item.dataset_id,
                    item.filename,
                    exclude_urls=seen,
                    pid=item.pid,
                    expected_sha256=item.sha256,
                    expected_size=item.size_bytes,
                )
                clean_s, _ = sanitize_download_urls(
                    stac_urls, filename=item.filename, allow_private=True
                )
                for u in clean_s:
                    if u not in seen:
                        seen.add(u)
                        extra.append(u)
            except (_CancelledError, asyncio.CancelledError):
                raise
            except Exception as exc:
                nonlocal last_err
                last_err = exc
        if item.project == "cmip6" and config.solr_fallback:
            try:
                solr_urls = await lookup_solr_replicas(
                    item.filename,
                    expected_sha256=item.sha256,
                    expected_tracking_id=item.tracking_id,
                    exclude_urls=seen,
                    proxy=config.proxy,
                    http_client=client,
                )
                clean_r, _ = sanitize_download_urls(
                    solr_urls, filename=item.filename, allow_private=True
                )
                for u in clean_r:
                    if u not in seen:
                        seen.add(u)
                        extra.append(u)
            except (_CancelledError, asyncio.CancelledError):
                raise
            except Exception as exc:
                last_err = exc
        item.urls = list(dict.fromkeys([*item.urls, *extra]))
        return extra

    async def try_urls(candidates: list[str]) -> tuple[str | None, ValidationOutcome | None]:
        nonlocal last_err, last_url_tried
        ordered = health.rank_urls(candidates) if health is not None else candidates
        if health and ordered and (ctx := _transfer.get()):
            ctx[1].event(
                item,
                "ROUTE",
                selected=health._host(ordered[0]),
                ranking=health.evaluate(ordered),
                policy="health, throughput, original order",
            )

        if (
            use_segmented
            and config.verify_checksum
            and item.sha256
            and item.size_bytes is not None
            and len(ordered) >= 2
        ):
            distinct: list[str] = []
            seen_hosts: set[str] = set()
            for cu in ordered:
                if health is not None and health.is_penalized(cu):
                    continue
                hk = HostHealthTracker._host(cu)
                if hk and hk not in seen_hosts:
                    seen_hosts.add(hk)
                    distinct.append(cu)
                if len(distinct) >= min(config.segment_count, 4):
                    break
            if len(distinct) >= 2 and not any(
                dest.parent.glob(f"{glob.escape(dest.name)}.part.*.seg")
            ):
                flags = await asyncio.gather(
                    *(
                        _probe_range(
                            client,
                            u,
                            item.size_bytes,
                            require_exact_size=True,
                            timeout=config.stall_seconds,
                        )
                        for u in distinct
                    )
                )
                range_ok = [u for u, ok in zip(distinct, flags, strict=True) if ok]
                if len(range_ok) >= 2:
                    _check_cancel(cancel_event)
                    last_url_tried = range_ok[0]
                    dest.with_name(dest.name + ".part").unlink(missing_ok=True)
                    try:
                        part, _nb, used = await _download_segmented(
                            client,
                            range_ok,
                            item,
                            dest,
                            config,
                            cancel_event,
                            set_bucket,
                            add_bucket,
                            clear_segments_buckets,
                            if_range_cache,
                            already_probed=True,
                            health=health,
                        )
                        return used[0], await _validate_and_commit(part)
                    except (_CancelledError, asyncio.CancelledError):
                        raise
                    except Exception as exc:
                        last_err = exc
                        dest.with_name(dest.name + ".part").unlink(missing_ok=True)
                        if isinstance(exc, (_ChecksumError, _ReadabilityError)):
                            _cleanup_segments(dest)
                        _reset_item_buckets()

        prev_url: str | None = None
        for url in ordered:
            # Clean stale .part / .seg bytes before switching replicas to avoid corrupt stitches
            if (
                prev_url is not None
                and url != prev_url
                and not (config.verify_checksum and item.sha256)
            ):
                dest.with_name(dest.name + ".part").unlink(missing_ok=True)
                _cleanup_segments(dest)
                _reset_item_buckets()
            prev_url = url

            for attempt in range(config.max_retries + 1):
                _check_cancel(cancel_event)
                last_url_tried = url
                t0 = time.monotonic()
                try:
                    if use_segmented:
                        part, net_bytes, _ = await _download_segmented(
                            client,
                            url,
                            item,
                            dest,
                            config,
                            cancel_event,
                            set_bucket,
                            add_bucket,
                            clear_segments_buckets,
                            if_range_cache,
                            health=health,
                        )
                    else:
                        part, net_bytes = await _download_single(
                            client,
                            url,
                            item,
                            dest,
                            config,
                            cancel_event,
                            set_bucket,
                            add_bucket,
                            if_range_cache,
                        )
                    readability = await _validate_and_commit(part)
                    if health is not None and net_bytes > 0:
                        health.record_success(url, net_bytes, max(time.monotonic() - t0, 1e-6))
                    return url, readability
                except (_CancelledError, asyncio.CancelledError):
                    raise
                except Exception as exc:
                    last_err = exc
                    if health is not None and _failure(exc)[0] != "HTTP_404":
                        health.record_failure(url, hard=_is_hard_host_error(exc))
                    if _is_non_retryable_http(exc) or isinstance(exc, _SegmentFailedError):
                        break
                    if attempt < config.max_retries:
                        await asyncio.sleep(min(0.5 * (2**attempt), 5.0))
        return None, None

    seen_urls = set(urls)
    pre_penalized = (not urls) or (health is not None and all(health.is_penalized(u) for u in urls))
    can_lookup = config.fallback_node_lookup or (item.project == "cmip6" and config.solr_fallback)
    extra_checked = False
    if can_lookup and pre_penalized:
        extra_checked = True
        urls.extend(await lookup_more_replicas(seen_urls))

    used_url, readability = await try_urls(urls)
    if used_url is None and can_lookup and not extra_checked:
        extra_urls = await lookup_more_replicas(seen_urls)
        if extra_urls:
            if not (config.verify_checksum and item.sha256):
                dest.with_name(dest.name + ".part").unlink(missing_ok=True)
                _cleanup_segments(dest)
            _reset_item_buckets()
            used_url, readability = await try_urls(extra_urls)

    if used_url is not None:
        try:
            final_path = dest
            final_sha = item.sha256.lower() if item.sha256 else None
            if post_processor is not None:
                try:
                    if ctx := _transfer.get():
                        _, journal, _ = ctx
                        # A crash during processing leaves an artifact of unknown identity.
                        journal.mark(
                            item.model_copy(update={"processed_path": str(dest), "sha256": None}),
                            "VERIFYING",
                        )
                    final_path = await post_processor.process(dest, item)
                    if not final_path.resolve().is_relative_to(out_dir.resolve()):
                        raise ValueError(f"PostProcessor output escapes output_dir: {final_path}")
                except BaseException:
                    dest.unlink(missing_ok=True)
                    raise
                final_sha = await asyncio.to_thread(compute_sha256, final_path)
            final_size = final_path.stat().st_size
            if clear_segments_buckets is not None:
                clear_segments_buckets(item.dest_path)
            if set_bucket is not None:
                set_bucket(item.dest_path, item.size_bytes or final_size)
            return FileDownloadResult(
                filename=final_path.name,
                dest_path=str(final_path),
                planned_dest_path=item.dest_path,
                status="downloaded",
                bytes_downloaded=final_size,
                size_bytes=final_size if post_processor else (item.size_bytes or final_size),
                sha256=final_sha,
                sha256_verified=bool(config.verify_checksum and final_sha is not None),
                source=item.source,
                url_used=used_url,
                readability=readability,
            )
        except (_CancelledError, asyncio.CancelledError):
            raise
        except Exception as exc:
            last_err = exc

    _reset_item_buckets()
    return FileDownloadResult(
        filename=item.filename,
        dest_path=item.dest_path,
        planned_dest_path=item.dest_path,
        status="failed",
        bytes_downloaded=0,
        size_bytes=item.size_bytes,
        sha256=item.sha256,
        sha256_verified=False,
        source=item.source,
        url_used=last_url_tried or (urls[0] if urls else None),
        error_type=_failure(last_err)[0],
        retry_after=_failure(last_err)[1],
        error=f"{type(last_err).__name__}: {last_err}"
        if last_err
        else "All download attempts failed",
    )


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
) -> DownloadReport:
    """Execute a DownloadPlan concurrently with resume, checksums, and manifest output."""
    cfg = config or DownloadConfig()
    plan.check_coverage()
    if plan.deferred_repair:
        checked = await asyncio.to_thread(repair_plan, plan.output_dir, plan.max_total_gb)
        if [(f.dest_path, f.sha256) for f in checked.files] != [
            (f.dest_path, f.sha256) for f in plan.files
        ]:
            raise ValueError("Repair queue changed. Inspect a new dry run.")
        plan = checked
        if plan.exceeds_limit:
            raise ValueError("confirmation_required: " + plan.confirmation_reason())
    active_val = resolve_validator(
        validator=validator, validate_netcdf=cfg.validate_netcdf, validate_cmd=cfg.validate_cmd
    )
    if plan.files_to_download > 0 and not plan.disk_ok:
        raise InsufficientDiskSpaceError(
            f"Insufficient free disk space in {plan.output_dir}: "
            f"need {plan.bytes_to_download} B, free {plan.free_disk_bytes} B"
        )

    started_at = datetime.now(timezone.utc).isoformat()
    out_dir = Path(plan.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    total_files = len(plan.files)
    total_bytes = plan.total_bytes
    completed_files = 0
    active_file: str | None = None
    byte_buckets: dict[str, int] = {
        f.dest_path: (f.size_bytes or 0)
        for f in plan.files
        if f.status in ("skip_verified", "skip_local")
    }
    lock = asyncio.Lock()
    sem = asyncio.Semaphore(cfg.concurrency)
    last_emit = 0.0
    emit_pending = False
    progress_tasks: set[asyncio.Task[None]] = set()

    def _current_bytes() -> int:
        return sum(byte_buckets.values())

    def _set_bucket(key: str, val: int) -> None:
        byte_buckets[key] = max(0, val)

    def _on_progress_task_done(task: asyncio.Task[None]) -> None:
        progress_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def _add_bucket(key: str, delta: int) -> None:
        nonlocal emit_pending
        byte_buckets[key] = byte_buckets.get(key, 0) + delta
        if on_progress is not None and (time.monotonic() - last_emit) >= 0.5 and not emit_pending:
            emit_pending = True
            t = asyncio.get_running_loop().create_task(_throttled_progress())
            progress_tasks.add(t)
            t.add_done_callback(_on_progress_task_done)

    def _clear_seg_buckets(dest_key: str) -> None:
        prefix = f"{dest_key}#seg"
        for k in [k for k in byte_buckets if k.startswith(prefix)]:
            del byte_buckets[k]

    async def _throttled_progress() -> None:
        nonlocal last_emit, emit_pending
        try:
            async with lock:
                now = time.monotonic()
                if (now - last_emit) < 0.5:
                    return
                last_emit = now
                await _emit_progress(
                    on_progress,
                    completed_files,
                    total_files,
                    _current_bytes(),
                    total_bytes,
                    active_file,
                )
        finally:
            emit_pending = False

    owns_client = http_client is None
    max_conns = max(cfg.concurrency * (cfg.segment_count if cfg.segmented else 1) + 4, 16)
    client = http_client or httpx.AsyncClient(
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

    manifest_lock = asyncio.Lock()
    plan_index = {f.dest_path: f for f in plan.files}
    pending: list[FileDownloadResult] = []
    next_snapshot = 1
    last_snapshot = 0.0

    async def flush():
        nonlocal next_snapshot, last_snapshot
        if pending:
            batch = pending[:]
            await _write_thread(write_manifest, out_dir, plan, batch, plan_index)
            del pending[: len(batch)]
            next_snapshot = min(next_snapshot * 2, total_files)
            last_snapshot = time.monotonic()

    last_health_save = time.monotonic()
    stats_path = default_host_stats_path() if cfg.persist_host_stats else None
    health = HostHealthTracker(persist_path=stats_path)
    await asyncio.to_thread(health.load)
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
    try:
        journal = Journal(out_dir, plan)
    except BaseException:
        if owns_client:
            await client.aclose()
        raise
    budgets: defaultdict[str, _Budget] = defaultdict(_Budget)
    try:

        async def run_one(item: PlannedFile) -> FileDownloadResult:
            _transfer.set((budgets, journal, item))
            received = 0
            last_update = 0.0

            def record(key, n):
                nonlocal received, last_update
                received += n
                if on_bytes:
                    on_bytes(n)
                _add_bucket(key, n)
                if time.monotonic() - last_update >= 3:
                    last_update = time.monotonic()
                    with journal.db:
                        journal.db.execute(
                            "UPDATE files SET active=?,updated=? WHERE dest=?",
                            (received, time.time(), item.dest_path),
                        )
                journal.sample(n)

            attempt = 0
            while True:
                async with sem:
                    if admission is not None:
                        await admission.wait()
                    _check_cancel(cancel_event)
                    journal.mark(item, "DOWNLOADING", active=received)
                    res = await attempt_one(item, record)
                    if (
                        res.status != "failed"
                        or attempt == cfg.recovery_rounds
                        or item.status != "download"
                    ):
                        return await complete(item, res, received)
                delay = max(res.retry_after, min(21600, 60 * 5**attempt))
                attempt += 1
                journal.mark(
                    item,
                    "RETRY_WAIT",
                    retry=time.time() + delay,
                    error=res.error_type,
                    active=received,
                )
                if cancel_event is None:
                    await asyncio.sleep(delay)
                else:
                    try:
                        await asyncio.wait_for(cancel_event.wait(), delay)
                    except asyncio.TimeoutError:
                        pass
                    _check_cancel(cancel_event)

        async def complete(item, res, received):
            if res.status != "failed":
                if item.pending_check == "external" and not (validator or cfg.validate_cmd):
                    res.readability = "unavailable"
                elif res.readability == "ok":
                    item.pending_check = None
                if post_processor and res.status == "downloaded":
                    item.processed_path = res.dest_path
                    item.size_bytes, item.sha256 = res.size_bytes, res.sha256
            res.bytes_downloaded = received
            size = item.size_bytes or res.size_bytes or 0
            if res.status == "skipped":
                _set_bucket(item.dest_path, size)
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
                    "CORRUPT"
                    if res.error_type in ("_ChecksumError", "_ReadabilityError")
                    else "BLOCKED"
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
            journal.sample(
                completed=min(size, received) if res.status == "downloaded" else 0, force=True
            )
            return await finish(item, res)

        async def attempt_one(item, record):
            nonlocal last_emit, active_file
            _check_cancel(cancel_event)
            async with lock:
                active_file = item.filename
                last_emit = time.monotonic()
                await _emit_progress(
                    on_progress,
                    completed_files,
                    total_files,
                    _current_bytes(),
                    total_bytes,
                    item.filename,
                )
            return await _download_item(
                client,
                out_dir,
                item,
                cfg,
                stac_client,
                post_processor,
                cancel_event,
                _set_bucket,
                record,
                _clear_seg_buckets,
                health=health,
                validator=(
                    None
                    if item.pending_check == "external" and check_kind != "external"
                    else active_val
                    or (validate_netcdf_file if item.pending_check == "netcdf" else None)
                ),
            )

        async def finish(item, res):
            nonlocal completed_files, last_emit, last_health_save
            if res.status in ("downloaded", "skipped"):
                pending.append(res)
            async with manifest_lock:
                if (
                    on_file_complete
                    or len(pending) >= next_snapshot
                    or time.monotonic() - last_snapshot >= 15
                ):
                    await flush()
                if (
                    health.persist_path is not None
                    and res.status in ("downloaded", "failed")
                    and (time.monotonic() - last_health_save) >= 15.0
                ):
                    last_health_save = time.monotonic()
                    await asyncio.to_thread(health.save)
            async with lock:
                completed_files += 1
                last_emit = time.monotonic()
                await _emit_progress(
                    on_progress,
                    completed_files,
                    total_files,
                    _current_bytes(),
                    total_bytes,
                    item.filename,
                )
            if on_file_complete is not None:
                maybe = on_file_complete(res)
                if inspect.isawaitable(maybe):
                    await maybe
            return res

        by_host: defaultdict[str, deque[int]] = defaultdict(deque)
        for i, item in enumerate(plan.files):
            by_host[HostHealthTracker._host(item.urls[0]) if item.urls else ""].append(i)
        groups = deque(by_host.values())
        order = []
        while groups:
            group = groups.popleft()
            order.append(group.popleft())
            if group:
                groups.append(group)
        done = await _gather_or_cancel(run_one(plan.files[i].model_copy()) for i in order)
        results = [r for _, r in sorted(zip(order, done, strict=True))]
        return _build_report(out_dir, plan, started_at, results)
    finally:
        for t in list(progress_tasks):
            t.cancel()
        if progress_tasks:
            await asyncio.gather(*progress_tasks, return_exceptions=True)
        try:
            await flush()
            await asyncio.to_thread(health.save)
            if owns_client:
                await client.aclose()
        finally:
            journal.close()
