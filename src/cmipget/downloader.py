from __future__ import annotations

import asyncio
import glob
import hashlib
import inspect
import os
import re
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from datetime import datetime, timezone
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
)
from cmipget.planner import compute_sha256, write_manifest
from cmipget.postprocess import PostProcessor
from cmipget.sources import HostHealthTracker, default_host_stats_path, lookup_solr_replicas
from cmipget.stac import ESGFStacClient

T = TypeVar("T")

ProgressCallback = Callable[
    [int, int, int, int, str | None],
    None | Awaitable[None],
]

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
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return 400 <= code < 500 and code not in (408, 429)
    return False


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
    async with client.stream("GET", url, headers=headers) as resp:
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
        write_task: asyncio.Task[int] | None = None
        try:
            chunk_iter = resp.aiter_bytes(chunk_size=256 * 1024)
            while True:
                try:
                    if min_speed_bps > 0:
                        chunk = await asyncio.wait_for(anext(chunk_iter), timeout=stall_seconds)
                    else:
                        chunk = await anext(chunk_iter)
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

                write_task = asyncio.create_task(asyncio.to_thread(fh.write, chunk))
                await write_task
                write_task = None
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
            if write_task is not None:
                await asyncio.gather(write_task, return_exceptions=True)
            fh.close()
        return resp.status_code, written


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

    if part.is_file():
        existing = part.stat().st_size
        if expected_size is not None and existing > expected_size:
            part.unlink()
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
            part.unlink()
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
        expected_size - existing
        if (expected_size is not None and existing > 0)
        else expected_size
    )
    status, _ = await _stream_to_file(
        client,
        url,
        part,
        headers=headers,
        append=existing > 0,
        expected_start=existing if existing > 0 else None,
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
        part.unlink(missing_ok=True)
        raise RuntimeError(f"Size mismatch: got {actual_size} bytes, expected {expected_size}")

    if config.verify_checksum and expected_sha:
        actual_sha = await asyncio.to_thread(compute_sha256, part)
        if actual_sha != expected_sha:
            part.unlink(missing_ok=True)
            raise _ChecksumError(f"SHA-256 mismatch: got {actual_sha}, expected {expected_sha}")
    _cleanup_segments(dest)
    return part, transferred


async def _probe_range(client: httpx.AsyncClient, url: str, expected_size: int) -> bool:
    try:
        async with client.stream("GET", url, headers={"Range": "bytes=0-0"}) as resp:
            if resp.status_code != 206:
                return False
            cr = resp.headers.get("Content-Range", "").strip()
            m = _RANGE_PROBE_RE.match(cr)
            if not m:
                return False
            await resp.aread()
            total_str = m.group(1)
            return True if total_str == "*" else int(total_str) == expected_size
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
    url: str,
    item: PlannedFile,
    dest: Path,
    config: DownloadConfig,
    cancel_event: asyncio.Event | None,
    set_bucket: Callable[[str, int], None] | None = None,
    add_bucket: Callable[[str, int], None] | None = None,
    clear_segments_buckets: Callable[[str], None] | None = None,
    if_range_cache: dict[str, str] | None = None,
) -> tuple[Path, int]:
    expected_size = item.size_bytes
    n = config.segment_count
    if expected_size is None or expected_size < max(n, 2):
        return await _download_single(
            client, url, item, dest, config, cancel_event, set_bucket, add_bucket, if_range_cache
        )
    if not await _probe_range(client, url, expected_size):
        return await _download_single(
            client, url, item, dest, config, cancel_event, set_bucket, add_bucket, if_range_cache
        )

    seg_size = expected_size // n
    ranges = [
        (i * seg_size, expected_size - 1 if i == n - 1 else (i + 1) * seg_size - 1)
        for i in range(n)
    ]
    per_seg_min = (
        min(config.min_speed_bps, max(1024, config.min_speed_bps // n))
        if config.min_speed_bps > 0
        else 0
    )
    expected_sha = item.sha256.lower() if item.sha256 else None
    transferred = 0

    async def fetch_segment(idx: int, start: int, end: int) -> Path:
        seg_path = dest.with_name(f"{dest.name}.part.{start}-{end}.seg")
        _assert_not_symlink(seg_path)
        bkey = f"{item.dest_path}#seg{idx}"
        target_len = end - start + 1
        last_err: Exception | None = None
        for attempt in range(config.max_retries + 1):
            _check_cancel(cancel_event)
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

            def _on_seg_bytes(nb: int, k: str = bkey) -> None:
                nonlocal transferred
                transferred += nb
                if add_bucket is not None:
                    add_bucket(k, nb)

            try:
                await _stream_to_file(
                    client,
                    url,
                    seg_path,
                    headers={"Range": f"bytes={start + cur}-{end}"},
                    append=cur > 0,
                    expected_start=start + cur,
                    expected_end=end,
                    max_bytes=target_len - cur,
                    min_speed_bps=per_seg_min,
                    stall_seconds=config.stall_seconds,
                    cancel_event=cancel_event,
                    require_206=True,
                    on_bytes=_on_seg_bytes,
                )
                if seg_path.stat().st_size == target_len:
                    return seg_path
                raise RuntimeError(
                    f"Segment {idx} incomplete: {seg_path.stat().st_size}/{target_len}"
                )
            except (_CancelledError, _RangeUnsupportedError, asyncio.CancelledError):
                raise
            except Exception as exc:
                last_err = exc
                if _is_non_retryable_http(exc):
                    raise
                if attempt < config.max_retries:
                    await asyncio.sleep(min(0.5 * (2**attempt), 4.0))
        raise _SegmentFailedError(f"Segment {idx} failed: {last_err}") from last_err

    try:
        seg_paths = await _gather_or_cancel(
            fetch_segment(i, s, e) for i, (s, e) in enumerate(ranges)
        )
    except _RangeUnsupportedError:
        _cleanup_segments(dest)
        if clear_segments_buckets is not None:
            clear_segments_buckets(item.dest_path)
        return await _download_single(
            client, url, item, dest, config, cancel_event, set_bucket, add_bucket, if_range_cache
        )

    part = dest.with_name(dest.name + ".part")
    total_written, actual_sha = await asyncio.to_thread(_merge_and_hash_segments, seg_paths, part)
    _cleanup_segments(dest)
    if total_written != expected_size:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"Merged size mismatch: got {total_written}, expected {expected_size}")

    if config.verify_checksum and expected_sha and actual_sha != expected_sha:
        part.unlink(missing_ok=True)
        raise _ChecksumError(f"SHA-256 mismatch: got {actual_sha}, expected {expected_sha}")
    return part, transferred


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
) -> FileDownloadResult:
    dest = Path(item.dest_path)
    if not dest.resolve().is_relative_to(out_dir.resolve()):
        raise ValueError(f"Planned destination escapes output_dir: {item.dest_path}")
    _assert_not_symlink(dest)

    if item.status == "skip_verified":
        return FileDownloadResult(
            filename=item.filename,
            dest_path=item.dest_path,
            planned_dest_path=item.dest_path,
            status="skipped",
            bytes_downloaded=0,
            size_bytes=item.size_bytes,
            sha256=item.sha256,
            sha256_verified=bool(config.verify_checksum and item.sha256),
            source=item.source,
            url_used=item.urls[0] if item.urls else None,
        )

    if item.status == "skip_local":
        local_src = item.local_source_path or item.dest_path
        local_p = Path(local_src)
        if local_p.is_symlink() or not local_p.is_file():
            raise FileNotFoundError(f"Local pool file missing or symlinked: {local_src}")
        return FileDownloadResult(
            filename=item.filename,
            dest_path=local_src,
            planned_dest_path=item.dest_path,
            status="skipped",
            bytes_downloaded=0,
            size_bytes=item.size_bytes,
            sha256=item.sha256,
            sha256_verified=bool(config.verify_checksum and item.sha256),
            source="local_pool",
            url_used=local_p.resolve().as_uri(),
        )

    urls = list(item.urls)
    use_segmented = (
        config.segmented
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

    async def lookup_more_replicas(seen: set[str]) -> list[str]:
        extra: list[str] = []
        if config.fallback_node_lookup and stac_client is not None:
            try:
                stac_urls = await stac_client.lookup_replica_urls(
                    item.project,
                    item.dataset_id,
                    item.filename,
                    exclude_urls=seen,
                    pid=item.pid,
                )
                for u in stac_urls:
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
                for u in solr_urls:
                    if u not in seen:
                        seen.add(u)
                        extra.append(u)
            except (_CancelledError, asyncio.CancelledError):
                raise
            except Exception as exc:
                last_err = exc
        return extra

    async def try_urls(candidates: list[str]) -> str | None:
        nonlocal last_err, last_url_tried
        ordered = health.rank_urls(candidates) if health is not None else candidates
        prev_url: str | None = None
        for url in ordered:
            # Clean stale .part / .seg bytes before switching replicas to avoid corrupt stitches
            if prev_url is not None and url != prev_url:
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
                        part, net_bytes = await _download_segmented(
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
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(part, dest)
                    if health is not None and net_bytes > 0:
                        elapsed = max(time.monotonic() - t0, 1e-6)
                        health.record_success(url, net_bytes, elapsed)
                    return url
                except (_CancelledError, asyncio.CancelledError):
                    raise
                except Exception as exc:
                    last_err = exc
                    if health is not None:
                        health.record_failure(url, hard=_is_hard_host_error(exc))
                    if _is_non_retryable_http(exc):
                        break
                    if isinstance(exc, _SegmentFailedError):
                        break
                    if attempt < config.max_retries:
                        await asyncio.sleep(min(0.5 * (2**attempt), 5.0))
        return None

    seen_urls = set(urls)
    pre_penalized = (not urls) or (
        health is not None and all(health.is_penalized(u) for u in urls)
    )
    can_lookup = config.fallback_node_lookup or (item.project == "cmip6" and config.solr_fallback)
    extra_checked = False
    if can_lookup and pre_penalized:
        extra_checked = True
        extra_urls = await lookup_more_replicas(seen_urls)
        urls.extend(extra_urls)

    used_url = await try_urls(urls)
    if used_url is None and can_lookup and not extra_checked:
        extra_urls = await lookup_more_replicas(seen_urls)
        if extra_urls:
            dest.with_name(dest.name + ".part").unlink(missing_ok=True)
            _cleanup_segments(dest)
            _reset_item_buckets()
            used_url = await try_urls(extra_urls)

    if used_url is not None:
        try:
            final_path = dest
            final_sha = item.sha256.lower() if item.sha256 else None
            if post_processor is not None:
                try:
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
        error=str(last_err) if last_err else "All download attempts failed",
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
    total_downloaded = sum(r.bytes_downloaded for r in results if r.status == "downloaded")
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
    cancel_event: asyncio.Event | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> DownloadReport:
    """Execute a DownloadPlan concurrently with resume, checksums, and manifest output."""
    cfg = config or DownloadConfig()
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
            read=cfg.read_timeout,
            write=30.0,
            pool=30.0,
        ),
        limits=httpx.Limits(max_connections=max_conns, max_keepalive_connections=max_conns),
        headers={"User-Agent": USER_AGENT},
    )

    completed_results: list[FileDownloadResult] = []
    stats_path = default_host_stats_path() if cfg.persist_host_stats else None
    health = HostHealthTracker(persist_path=stats_path)
    await asyncio.to_thread(health.load)
    try:
        async def run_one(item: PlannedFile) -> FileDownloadResult:
            nonlocal completed_files, last_emit, active_file
            async with sem:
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
                res = await _download_item(
                    client,
                    out_dir,
                    item,
                    cfg,
                    stac_client,
                    post_processor,
                    cancel_event,
                    _set_bucket,
                    _add_bucket,
                    _clear_seg_buckets,
                    health=health,
                )
                async with lock:
                    completed_files += 1
                    completed_results.append(res)
                    last_emit = time.monotonic()
                    await _emit_progress(
                        on_progress,
                        completed_files,
                        total_files,
                        _current_bytes(),
                        total_bytes,
                        item.filename,
                    )
                return res

        results = await _gather_or_cancel(run_one(item) for item in plan.files)
    except BaseException:
        if completed_results:
            partial = _build_report(out_dir, plan, started_at, completed_results)
            await asyncio.to_thread(write_manifest, out_dir, plan, partial)
        raise
    finally:
        for t in list(progress_tasks):
            t.cancel()
        if progress_tasks:
            await asyncio.gather(*progress_tasks, return_exceptions=True)
        await asyncio.to_thread(health.save)
        if owns_client:
            await client.aclose()

    report = _build_report(out_dir, plan, started_at, results)
    await asyncio.to_thread(write_manifest, out_dir, plan, report)
    return report
