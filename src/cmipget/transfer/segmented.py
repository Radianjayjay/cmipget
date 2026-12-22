from __future__ import annotations

import asyncio
import errno
import hashlib
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from cmipget.core.space import _DISK_BUFFER_BYTES, _free_disk_bytes
from cmipget.models import (
    DownloadConfig,
    PlannedFile,
)
from cmipget.transfer.common import (
    _assert_not_symlink,
    _check_cancel,
    _cleanup_segments,
    _gather_or_cancel,
    _saved_segments,
    _write_thread,
)
from cmipget.transfer.errors import (
    MergeSpaceError,
    _CancelledError,
    _ChecksumError,
    _IfRangeMismatch,
    _RangeUnsupportedError,
    _SegmentFailedError,
)
from cmipget.transfer.health import HostHealthTracker
from cmipget.transfer.http import (
    _connection,
    _disk_digest,
    _download_single,
    _quarantine,
    _stream_to_file,
)
from cmipget.transfer.ranges import RangeFile
from cmipget.transfer.retry import _failure, _is_hard_host_error, _is_non_retryable_http

_BLOCK_SIZE = 64 * 1024**2
_DIRECT_MIN = 32 * 1024**2
_RANGE_PROBE_RE = re.compile(r"^bytes 0-0/(\d+|\*)$")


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
        async with (
            _connection(url, headers),
            client.stream("GET", url, headers=headers) as resp,
        ):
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


def _merge_and_hash_segments(
    seg_paths: list[Path], part: Path, stop: threading.Event | None = None
) -> tuple[int, str]:
    _assert_not_symlink(part)
    staging = part.with_name(f".{uuid.uuid4().hex}.merge")
    required = sum(path.stat().st_size for path in seg_paths) + _DISK_BUFFER_BYTES
    if _free_disk_bytes(part.parent) <= required:
        raise MergeSpaceError(required)
    hasher = hashlib.sha256()
    total_written = 0
    try:
        with staging.open("xb") as out_fh:
            for seg_path in seg_paths:
                with seg_path.open("rb") as in_fh:
                    while chunk := in_fh.read(1024 * 1024):
                        if stop and stop.is_set():
                            raise asyncio.CancelledError
                        if _free_disk_bytes(part.parent) <= required - total_written:
                            raise MergeSpaceError(required)
                        out_fh.write(chunk)
                        hasher.update(chunk)
                        total_written += len(chunk)
        staging.replace(part)
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
            raise MergeSpaceError(required) from exc
        raise
    finally:
        staging.unlink(missing_ok=True)
    return total_written, hasher.hexdigest()


def _ranges(size: int, count: int) -> list[tuple[int, int]]:
    width = size // count
    return [(i * width, size - 1 if i == count - 1 else (i + 1) * width - 1) for i in range(count)]


def _segment_layout(
    dest: Path, expected_size: int, n: int, saved: set[tuple[int, int]]
) -> list[tuple[int, int]]:
    n = max(n, min(65536, (expected_size + _BLOCK_SIZE - 1) // _BLOCK_SIZE))

    ranges = _ranges(expected_size, n)
    # Reuse on-disk segment boundaries when segment_count changed between runs;
    # a crashed run may leave only some .seg files, so rebuild the old tiling.
    if saved and not saved.issubset(ranges):
        # Old layouts had 2..16 segments. Never allocate from an untrusted filename.
        for count in range(2, min(16, expected_size) + 1):
            old = _ranges(expected_size, count)
            if saved.issubset(old):
                ranges = old
                break
        else:
            _cleanup_segments(dest)
            saved.clear()

    return ranges


async def _merge_segments(dest, seg_paths, expected_size, expected_sha) -> Path:
    part = dest.with_name(dest.name + ".part")
    stop = threading.Event()
    total_written, actual_sha = await _write_thread(
        _merge_and_hash_segments, seg_paths, part, stop, stop=stop
    )
    _cleanup_segments(dest)
    if total_written != expected_size:
        _quarantine(part, "Merged size mismatch")
        raise RuntimeError(f"Merged size mismatch: got {total_written}, expected {expected_size}")

    if expected_sha and actual_sha != expected_sha:
        _quarantine(part, f"SHA-256 mismatch: {actual_sha}")
        raise _ChecksumError(f"SHA-256 mismatch: got {actual_sha}, expected {expected_sha}")

    return part


@dataclass
class _Segments:
    """Share mirror and byte accounting across a bounded set of workers."""

    client: httpx.AsyncClient
    url_list: list[str]
    item: PlannedFile
    dest: Path
    config: DownloadConfig
    expected_size: int
    expected_sha: str | None
    cancel_event: asyncio.Event | None
    set_bucket: Callable[[str, int], None] | None
    add_bucket: Callable[[str, int], None] | None
    if_range_cache: dict[str, str] | None
    health: HostHealthTracker | None
    direct: RangeFile | None = None
    transferred: int = field(default=0, init=False)
    used_mirrors: list[str] = field(default_factory=list, init=False)

    async def _request(self, idx, seg_url, seg_path, start, end, cur, on_bytes) -> None:
        target_len = end - start + 1
        per_seg_min = (
            min(
                self.config.min_speed_bps,
                max(1024, self.config.min_speed_bps // self.config.segment_count),
            )
            if self.config.min_speed_bps > 0
            else 0
        )

        validator = self.if_range_cache.get(seg_url) if cur and self.if_range_cache else None
        seg_headers = {"Range": f"bytes={start + cur}-{end}"}
        if validator:
            seg_headers["If-Range"] = validator

        seg_resp_hdrs: dict[str, str] = {}

        direct = self.direct

        def checkpoint(n):
            if direct:
                direct.save(idx, cur + n)

        async def request_range():
            seg_resp_hdrs.clear()
            await _stream_to_file(
                self.client,
                seg_url,
                seg_path,
                headers=seg_headers,
                append=cur > 0,
                position=start + cur if direct else None,
                checkpoint=checkpoint if direct else None,
                expected_start=start + cur,
                expected_end=end,
                expected_total=self.expected_size,
                max_bytes=target_len - cur,
                min_speed_bps=per_seg_min,
                stall_seconds=self.config.stall_seconds,
                cancel_event=self.cancel_event,
                require_206=True,
                on_bytes=on_bytes,
                response_headers_out=seg_resp_hdrs,
            )

        try:
            await request_range()
        except _IfRangeMismatch:
            # A different backend can serve identical bytes with a new ETag.
            # Never append the 200 body. Require a valid 206 and verify the merge.
            if not (validator and self.config.verify_checksum and self.expected_sha):
                raise
            if self.if_range_cache is not None and self.if_range_cache.get(seg_url) == validator:
                self.if_range_cache.pop(seg_url)
            del seg_headers["If-Range"]
            _check_cancel(self.cancel_event)
            await request_range()
        finally:
            received_validator = seg_resp_hdrs.get("etag") or seg_resp_hdrs.get("last-modified")
            if self.if_range_cache is not None and received_validator:
                self.if_range_cache[seg_url] = received_validator

    async def fetch(self, idx: int, start: int, end: int, mirror_pos: int) -> Path:
        is_multi = len(self.url_list) > 1

        seg_path = (
            self.direct.path
            if self.direct
            else self.dest.with_name(f"{self.dest.name}.part.{start}-{end}.seg")
        )
        _assert_not_symlink(seg_path)
        bkey = f"{self.item.dest_path}#seg{idx}"
        target_len = end - start + 1
        last_err: Exception | None = None
        total_attempts = self.config.max_retries + len(self.url_list)
        prev_url: str | None = None
        tried: set[str] = set()

        for attempt in range(total_attempts):
            _check_cancel(self.cancel_event)
            seg_url = self.url_list[mirror_pos % len(self.url_list)]
            tried.add(seg_url)
            if prev_url is not None and seg_url != prev_url:
                if not (self.config.verify_checksum and self.expected_sha):
                    seg_path.unlink(missing_ok=True)
                if self.set_bucket is not None:
                    self.set_bucket(bkey, 0)
            prev_url = seg_url

            def completed():
                if self.direct:
                    return self.direct.offset(idx, target_len)
                return seg_path.stat().st_size if seg_path.is_file() else 0

            cur = completed()
            if cur == target_len:
                if self.set_bucket is not None:
                    self.set_bucket(bkey, cur)
                return seg_path
            if cur > target_len:
                seg_path.unlink(missing_ok=True)
                cur = 0
            if self.set_bucket is not None:
                self.set_bucket(bkey, cur)

            seg_bytes = 0
            t0 = time.monotonic()

            def _on_seg_bytes(nb: int, k: str = bkey) -> None:
                nonlocal seg_bytes
                self.transferred += nb
                seg_bytes += nb
                if self.add_bucket is not None:
                    self.add_bucket(k, nb)

            try:
                await self._request(idx, seg_url, seg_path, start, end, cur, _on_seg_bytes)
                if completed() == target_len:
                    if self.health is not None and seg_bytes > 0:
                        self.health.record_success(
                            seg_url,
                            0 if self.config.rate_limit_kib else seg_bytes,
                            max(time.monotonic() - t0, 1e-6),
                        )
                    if seg_url not in self.used_mirrors:
                        self.used_mirrors.append(seg_url)
                    return seg_path
                raise RuntimeError(f"Segment {idx} incomplete: {completed()}/{target_len}")
            except (_CancelledError, asyncio.CancelledError):
                raise
            except _RangeUnsupportedError as exc:
                if not is_multi:
                    raise
                last_err = exc
                if self.health is not None:
                    self.health.record_failure(seg_url, hard=False)
                mirror_pos += 1
            except Exception as exc:
                last_err = exc
                if self.health is not None and _failure(exc)[0] != "HTTP_404":
                    self.health.record_failure(seg_url, hard=_is_hard_host_error(exc))
                if _is_non_retryable_http(exc) and (
                    not is_multi or len(tried) >= len(self.url_list)
                ):
                    raise
                mirror_pos += 1
                if not is_multi or self.url_list[mirror_pos % len(self.url_list)] in tried:
                    if attempt + 1 < total_attempts:
                        await asyncio.sleep(min(0.5 * (2**attempt), 4.0))
        raise _SegmentFailedError(
            f"Segment {idx} failed: {type(last_err).__name__}: {last_err}"
        ) from last_err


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
    saved = {(start, end) for _, start, end in _saved_segments(dest)}

    async def single() -> tuple[Path, int, list[str]]:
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

    if (
        expected_size is None
        or expected_size < max(n, 2)
        or (
            not saved
            and not already_probed
            and not await _probe_range(
                client, primary_url, expected_size, timeout=config.stall_seconds
            )
        )
    ):
        return await single()
    ranges = _segment_layout(dest, expected_size, n, saved)
    expected_sha = item.sha256.lower() if item.sha256 else None

    # Existing segment files retain their original recovery path.
    direct = None
    if not saved and config.verify_checksum and expected_sha and expected_size >= _DIRECT_MIN:
        direct = RangeFile(dest, expected_size, expected_sha, len(ranges))
        if direct.count != len(ranges):
            ranges = _ranges(expected_size, direct.count)
    segments = _Segments(
        client,
        url_list,
        item,
        dest,
        config,
        expected_size,
        expected_sha,
        cancel_event,
        set_bucket,
        add_bucket,
        if_range_cache,
        health,
        direct,
    )
    try:
        queue = iter(enumerate(ranges))

        async def worker(mirror):
            for i, (a, b) in queue:
                await segments.fetch(i, a, b, mirror)

        await _gather_or_cancel(worker(i) for i in range(min(config.segment_count, len(ranges))))
    except _RangeUnsupportedError:
        if saved:
            raise
        _cleanup_segments(dest)
        if clear_segments_buckets is not None:
            clear_segments_buckets(item.dest_path)

        return await single()
    if direct:
        actual = await _disk_digest(direct.path, cancel_event)
        _check_cancel(cancel_event)
        part = dest.with_name(dest.name + ".part")
        _assert_not_symlink(part)
        direct.path.replace(part)
        direct.table.unlink(missing_ok=True)
        if actual != expected_sha:
            _quarantine(part, f"SHA-256 mismatch: {actual}")
            raise _ChecksumError(f"SHA-256 mismatch: got {actual}, expected {expected_sha}")
        return part, segments.transferred, segments.used_mirrors or [primary_url]
    seg_paths = [dest.with_name(f"{dest.name}.part.{a}-{b}.seg") for a, b in ranges]
    part = await _merge_segments(
        dest, seg_paths, expected_size, expected_sha if config.verify_checksum else None
    )
    return part, segments.transferred, segments.used_mirrors or [primary_url]
