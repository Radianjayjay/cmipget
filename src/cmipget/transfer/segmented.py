from __future__ import annotations

import asyncio
import errno
import hashlib
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx

from cmipget.core.space import _DISK_BUFFER_BYTES, _free_disk_bytes
from cmipget.models import DownloadConfig, PlannedFile
from cmipget.transfer import common as _c
from cmipget.transfer import errors as _e
from cmipget.transfer import http as _h
from cmipget.transfer.accounting import _current, _range_key
from cmipget.transfer.errors import MergeSpaceError, _SegmentFailedError
from cmipget.transfer.errors import _ChecksumError as _ChecksumError
from cmipget.transfer.health import HostHealthTracker
from cmipget.transfer.ranges import RangeFile

_BLOCK_SIZE, _DIRECT_MIN, _MERGE_STEP = 64 * 1024**2, 32 * 1024**2, 64 * 1024**2
_PROBE_RE = re.compile(r"^bytes 0-0/(\d+|\*)$")

async def _probe_range(
    client: httpx.AsyncClient, url: str, expected_size: int, *,
    require_exact_size: bool = False, timeout: float = 30,
) -> bool:
    hdrs = {"Range": "bytes=0-0"}
    async def _probe() -> bool:
        async with _h._connection(url, hdrs), client.stream("GET", url, headers=hdrs) as resp:
            resp.raise_for_status()
            content_range = resp.headers.get("Content-Range", "").strip()
            if resp.status_code != 206 or not (m := _PROBE_RE.match(content_range)):
                return False
            count = 0
            async for chunk in resp.aiter_bytes(chunk_size=2):
                if (count := count + len(chunk)) > 1:
                    return False
            size_matches = not require_exact_size if m[1] == "*" else int(m[1]) == expected_size
            return count == 1 and size_matches
    try:
        return await asyncio.wait_for(_probe(), timeout)
    except (_e._CancelledError, asyncio.CancelledError):
        raise
    except Exception:
        return False

def _merge_and_hash_segments(
    seg_paths: list[Path], part: Path, stop: threading.Event | None = None
) -> tuple[int, str]:
    _c._assert_not_symlink(part)
    staging = part.with_name(f".{uuid.uuid4().hex}.merge")
    total_size = sum(p.stat().st_size for p in seg_paths)
    req = total_size + _DISK_BUFFER_BYTES
    if _free_disk_bytes(part.parent) <= req:
        raise MergeSpaceError(req)
    hasher, written, small, next_chk = hashlib.sha256(), 0, total_size < _MERGE_STEP, _MERGE_STEP
    try:
        with staging.open("xb") as out_fh:
            for sp in seg_paths:
                if small and _free_disk_bytes(part.parent) <= req - written:
                    raise MergeSpaceError(req)
                with sp.open("rb") as in_fh:
                    while chunk := in_fh.read(1024 * 1024):
                        if stop and stop.is_set():
                            raise asyncio.CancelledError
                        if not small and written >= next_chk:
                            if _free_disk_bytes(part.parent) <= req - written:
                                raise MergeSpaceError(req)
                            next_chk += _MERGE_STEP
                        out_fh.write(chunk)
                        hasher.update(chunk)
                        written += len(chunk)
        staging.replace(part)
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
            raise MergeSpaceError(req) from exc
        raise
    finally:
        staging.unlink(missing_ok=True)
    return written, hasher.hexdigest()

def _ranges(size: int, count: int) -> list[tuple[int, int]]:
    w = size // count
    return [(i * w, size - 1 if i == count - 1 else (i + 1) * w - 1) for i in range(count)]

def _segment_layout(
    dest: Path, sz: int, n: int, saved: set[tuple[int, int]]
) -> list[tuple[int, int]]:
    ranges = _ranges(sz, max(n, min(65536, (sz + _BLOCK_SIZE - 1) // _BLOCK_SIZE)))
    if saved and not saved.issubset(ranges):
        for cnt in range(2, min(16, sz) + 1):
            if saved.issubset(old := _ranges(sz, cnt)):
                return old
        _c._cleanup_segments(dest)
        saved.clear()
    return ranges

async def _download_segmented(
    client: httpx.AsyncClient, urls: str | list[str], item: PlannedFile, dest: Path,
    config: DownloadConfig, cancel_event: asyncio.Event | None,
    set_bucket: Callable[[str, int], None] | None = None,
    add_bucket: Callable[[str, int], None] | None = None,
    clear_segments_buckets: Callable[[str], None] | None = None,
    if_range_cache: dict[str, str] | None = None, *, already_probed: bool = False,
    health: HostHealthTracker | None = None, close_conn: bool = False,
) -> tuple[Path, int, list[str]]:
    url_list = [urls] if isinstance(urls, str) else list(urls)
    primary, exp_sz, n = url_list[0], item.size_bytes, config.segment_count
    saved_files = list(_c._saved_segments(dest))
    saved = {(s, e) for _, s, e in saved_files}
    accounting = _current()
    if accounting:
        for path, _, _ in saved_files:
            accounting.observe(path, path.stat().st_size)
    async def single() -> tuple[Path, int, list[str]]:
        part, nb = await _h._download_single(
            client, primary, item, dest, config, cancel_event,
            set_bucket, add_bucket, if_range_cache, close_conn=close_conn,
        )
        return part, nb, [primary]
    exp_sha = item.sha256.lower() if item.sha256 else None
    part_path = dest.with_name(dest.name + ".part")
    has_direct = (
        not saved and config.verify_checksum and bool(exp_sha)
        and exp_sz is not None and exp_sz >= _DIRECT_MIN
        and dest.with_name(dest.name + ".part.ranges.map").is_file()
    )

    def _promote_or_clean_direct(rf: RangeFile, seg_ranges: list[tuple[int, int]]) -> None:
        prefix = rf.contiguous_prefix(seg_ranges)
        for idx, (a, b) in enumerate(seg_ranges):
            if accounting:
                accounting.observe(_range_key(rf.path, idx), rf.offset(idx, b - a + 1))
        existing_part = part_path.stat().st_size if part_path.is_file() else 0
        if prefix > 0 and prefix > existing_part and not part_path.is_symlink():
            if existing_part > 0 and accounting:
                accounting.discard(part_path)
            if accounting:
                accounting.promote_range_prefix(rf.path, part_path, prefix)
            rf.close()
            with rf.path.open("r+b") as fh:
                fh.truncate(prefix)
            rf.path.replace(part_path)
            rf.table.unlink(missing_ok=True)
            if clear_segments_buckets:
                clear_segments_buckets(item.dest_path)
            if set_bucket:
                set_bucket(item.dest_path, prefix)
        else:
            if accounting:
                accounting.discard_ranges(rf.path)
            rf.close()
            if exp_sha and exp_sz is not None:
                RangeFile.cleanup(dest, exp_sz, exp_sha)
            if clear_segments_buckets:
                clear_segments_buckets(item.dest_path)

    if (exp_sz is None or exp_sz < max(n, 2) or (
        not saved and not has_direct and not already_probed
        and not await _probe_range(client, primary, exp_sz, timeout=config.stall_seconds)
    )):
        return await single()
    ranges = _segment_layout(dest, exp_sz, n, saved)
    direct: RangeFile | None = None
    if not saved and config.verify_checksum and exp_sha and exp_sz >= _DIRECT_MIN:
        if has_direct and (
            recovered := RangeFile.finish_interrupted_promotion(dest, exp_sz, exp_sha, part_path)
        ):
            if accounting:
                accounting.observe(part_path, recovered)
            if set_bucket:
                set_bucket(item.dest_path, recovered)
            return await single()
        try:
            direct = RangeFile(dest, exp_sz, exp_sha, len(ranges))
        except (ValueError, FileExistsError):
            return await single()
        if direct.count != len(ranges):
            ranges = _ranges(exp_sz, direct.count)
    transferred, used_mirrors, is_multi = 0, [], len(url_list) > 1
    per_min = (
        min(config.min_speed_bps, max(1024, config.min_speed_bps // n))
        if config.min_speed_bps > 0 else 0
    )

    def pick_mirror(dead: set[str], tried: set[str], pos: int) -> str | None:
        if not (alive := [u for u in url_list if u not in dead]):
            return None
        pool = alive
        if health is not None:
            ranked = health.rank_urls(alive)
            pool = [u for u in ranked if not health.is_penalized(u)] or ranked
        pick = [u for u in pool if u not in tried] or pool
        return pick[pos % len(pick)]

    async def req(idx: int, u: str, p: Path, s: int, e: int, cur: int, on_b, *, rc: bool) -> None:
        val = if_range_cache.get(u) if cur and if_range_cache else None
        hdrs = {"Range": f"bytes={s + cur}-{e}"}
        if val:
            hdrs["If-Range"] = val
        if rc:
            hdrs["Connection"] = "close"
        rh: dict[str, str] = {}
        async def send() -> None:
            rh.clear()
            await _h._stream_to_file(
                client, u, p, headers=hdrs, append=cur > 0, position=s + cur if direct else None,
                checkpoint=(lambda nb: direct.save(idx, cur + nb)) if direct else None,
                expected_start=s + cur, expected_end=e, expected_total=exp_sz,
                max_bytes=e - s + 1 - cur, min_speed_bps=per_min,
                stall_seconds=config.stall_seconds,
                cancel_event=cancel_event, require_206=True, on_bytes=on_b, response_headers_out=rh,
                accounting_key=_range_key(p, idx) if direct else p,
            )
        try:
            await send()
        except _e._IfRangeMismatch:
            if not (val and config.verify_checksum and exp_sha):
                raise
            if if_range_cache is not None and if_range_cache.get(u) == val:
                if_range_cache.pop(u)
            hdrs.pop("If-Range", None)
            _c._check_cancel(cancel_event)
            await send()
        finally:
            _h._save_etag(if_range_cache, u, rh)

    async def fetch(idx: int, s: int, e: int, mpos: int) -> None:
        nonlocal transferred
        sp = direct.path if direct else dest.with_name(f"{dest.name}.part.{s}-{e}.seg")
        _c._assert_not_symlink(sp)
        bkey, tlen, last_err = f"{item.dest_path}#seg{idx}", e - s + 1, None
        akey = _range_key(direct.path, idx) if direct else sp
        total_att = config.max_retries + len(url_list)
        prev_u, tried, dead, rc = None, set(), set(), close_conn

        def done() -> int:
            if direct:
                return direct.offset(idx, tlen)
            return sp.stat().st_size if sp.is_file() else 0
        for att in range(total_att):
            _c._check_cancel(cancel_event)
            if (u := pick_mirror(dead, tried, mpos)) is None:
                break
            tried.add(u)
            if prev_u and u != prev_u:
                if not (config.verify_checksum and exp_sha):
                    if accounting:
                        accounting.discard(akey)
                    sp.unlink(missing_ok=True)
                if set_bucket:
                    set_bucket(bkey, 0)
            prev_u, cur = u, done()
            if accounting:
                accounting.observe(akey, cur)
            if cur == tlen:
                if set_bucket:
                    set_bucket(bkey, cur)
                return
            if cur > tlen:
                if accounting:
                    accounting.discard(akey)
                sp.unlink(missing_ok=True)
                cur = 0
            if set_bucket:
                set_bucket(bkey, cur)
            sb, t0 = 0, time.monotonic()
            def on_sb(nb: int) -> None:
                nonlocal sb, transferred
                transferred, sb = transferred + nb, sb + nb
                if add_bucket:
                    add_bucket(bkey, nb)
            try:
                await req(idx, u, sp, s, e, cur, on_sb, rc=rc)
                if done() == tlen:
                    if health and sb > 0:
                        health.record_success(
                            u, 0 if config.rate_limit_kib else sb, max(time.monotonic() - t0, 1e-6)
                        )
                    if u not in used_mirrors:
                        used_mirrors.append(u)
                    return
                raise RuntimeError(f"Segment {idx} incomplete: {done()}/{tlen}")
            except (_e._CancelledError, asyncio.CancelledError):
                raise
            except _e._RangeUnsupportedError as exc:
                if not is_multi:
                    raise
                last_err, mpos = exc, mpos + 1
                dead.add(u)
                if health:
                    health.record_failure(u, hard=False)
                if len(dead) >= len(url_list):
                    raise
            except Exception as exc:
                last_err, mpos = exc, mpos + 1
                rc = isinstance(exc, (httpx.RemoteProtocolError, _e._StallError))
                if (
                    health
                    and not isinstance(exc, _e._Cooling)
                    and _e._failure(exc)[0] != "HTTP_404"
                ):
                    health.record_failure(u, hard=_e._is_hard_host_error(exc))
                if _e._is_non_retryable_http(exc):
                    dead.add(u)
                    if not is_multi or len(dead) >= len(url_list):
                        raise
                if not (rem := [x for x in url_list if x not in dead]):
                    break
                if all(x in tried for x in rem) and att + 1 < total_att:
                    await asyncio.sleep(min(0.5 * (2**att), 4.0))
        raise _SegmentFailedError(
            f"Segment {idx} failed: {type(last_err).__name__}: {last_err}"
        ) from last_err

    try:
        try:
            q = iter(enumerate(ranges))
            async def worker(m: int) -> None:
                for i, (a, b) in q:
                    await fetch(i, a, b, m)
            await _c._gather_or_cancel(worker(i) for i in range(min(n, len(ranges))))
        except _e._RangeUnsupportedError:
            if saved:
                raise
            if direct is not None:
                _promote_or_clean_direct(direct, ranges)
                direct = None
            else:
                _c._cleanup_segments(dest)
                if clear_segments_buckets:
                    clear_segments_buckets(item.dest_path)
            return await single()
        if direct is not None:
            actual = await _h._disk_digest(direct.path, cancel_event)
            _c._check_cancel(cancel_event)
            part = dest.with_name(dest.name + ".part")
            _c._assert_not_symlink(part)
            if accounting:
                accounting.discard(part)
                accounting.move_ranges(direct.path, part)
            direct.close()
            direct.path.replace(part)
            direct.table.unlink(missing_ok=True)
            _h._verify_sha(part, exp_sha, actual)
            return part, transferred, used_mirrors or [primary]
    finally:
        if direct is not None:
            direct.close()
    part, stop = dest.with_name(dest.name + ".part"), threading.Event()
    sps = [dest.with_name(f"{dest.name}.part.{a}-{b}.seg") for a, b in ranges]
    total_w, actual_sha = await _c._write_thread(
        _merge_and_hash_segments, sps, part, stop, stop=stop
    )
    if accounting:
        accounting.move(sps, part)
    _c._cleanup_segments(dest, discard=False)
    if total_w != exp_sz:
        _h._quarantine(part, "Merged size mismatch")
        raise RuntimeError(f"Merged size mismatch: got {total_w}, expected {exp_sz}")
    if config.verify_checksum:
        _h._verify_sha(part, exp_sha, actual_sha)
    return part, transferred, used_mirrors or [primary]
