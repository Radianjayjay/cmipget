from __future__ import annotations

import asyncio
import inspect
import os
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from cmipget.core.filesystem import fingerprint
from cmipget.core.security import sanitize_download_urls
from cmipget.discovery.solr import lookup_solr_replicas
from cmipget.discovery.stac import ESGFStacClient
from cmipget.models import DownloadConfig, FileDownloadResult, PlannedFile, ValidationOutcome
from cmipget.output.postprocess import FileValidator, PostProcessor
from cmipget.transfer import common as _c
from cmipget.transfer import errors as _e
from cmipget.transfer.accounting import _current
from cmipget.transfer.bandwidth import _transfer
from cmipget.transfer.health import HostHealthTracker
from cmipget.transfer.http import _disk_digest, _download_single, _quarantine
from cmipget.transfer.ranges import RangeFile
from cmipget.transfer.segmented import _download_segmented, _probe_range
from cmipget.validation.checksum import compute_sha256


async def _run_val(val: FileValidator, path: Path, var_id: str | None):
    if inspect.iscoroutinefunction(val):
        return await val(path, var_id)
    res = await asyncio.to_thread(val, path, var_id)
    return await res if inspect.isawaitable(res) else res


async def _reuse_local(
    item: PlannedFile,
    dest: Path,
    out_dir: Path,
    cfg: DownloadConfig,
    pp: PostProcessor | None,
    val: FileValidator | None,
    cancel_event: asyncio.Event | None = None,
) -> FileDownloadResult | None:
    if (
        item.status == "download"
        and cfg.verify_checksum
        and item.sha256
        and not pp
        and not item.processed_path
        and dest.is_file()
        and (item.size_bytes is None or dest.stat().st_size == item.size_bytes)
    ):
        before = fingerprint(dest, item.sha256)
        if await _disk_digest(dest, cancel_event) == item.sha256.lower():
            item = item.model_copy(update={"status": "skip_verified"})
            item._verified = before
    if item.status not in ("skip_verified", "skip_local"):
        return None
    pooled = item.status == "skip_local"
    path = Path(item.local_source_path) if pooled and item.local_source_path else dest
    if item.processed_path:
        path = Path(item.processed_path)
        if not path.resolve().is_relative_to(out_dir.resolve()):
            raise ValueError("Processed output escapes output directory")
    check: ValidationOutcome | None = None
    error: str | None = None
    if path.is_symlink() or not path.is_file():
        error = "Previously matched file is missing or symlinked"
    elif item.size_bytes is not None and path.stat().st_size != item.size_bytes:
        error = "Previously matched file changed size"
    elif (
        cfg.verify_checksum
        and item.sha256
        and item._verified != fingerprint(path, item.sha256)
    ):
        before_chk = fingerprint(path, item.sha256)
        if await _disk_digest(path, cancel_event) != item.sha256.lower():
            error = "Previously matched file changed checksum"
        elif fingerprint(path, item.sha256) == before_chk:
            item = item.model_copy()
            item._verified = before_chk
    if not error and val:
        v = await _run_val(val, path, item.variable_id)
        check = v.status
        if check == "corrupt":
            error = v.detail or "Existing file failed validation"
    res = FileDownloadResult(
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
        sha256_verified=bool(not error and cfg.verify_checksum and item.sha256),
        source="local_pool" if pooled else "local_reuse",
        url_used=path.resolve().as_uri() if pooled else None,
    )
    if not error and cfg.verify_checksum and item.sha256 and item._verified is not None:
        res._verified = item._verified
    return res


async def _download_item(
    client: httpx.AsyncClient,
    out_dir: Path,
    item: PlannedFile,
    cfg: DownloadConfig,
    stac: ESGFStacClient | None,
    pp: PostProcessor | None,
    cancel_event: asyncio.Event | None,
    set_bucket: Callable[[str, int], None] | None,
    add_bucket: Callable[[str, int], None] | None,
    clear_seg: Callable[[str], None] | None,
    health: HostHealthTracker | None = None,
    validator: FileValidator | None = None,
) -> FileDownloadResult:
    dest = Path(item.dest_path)
    if not dest.resolve().is_relative_to(out_dir.resolve()):
        raise ValueError(f"Planned destination escapes output_dir: {item.dest_path}")
    _c._assert_not_symlink(dest)
    reused = await _reuse_local(item, dest, out_dir, cfg, pp, validator, cancel_event)
    if reused is not None:
        return reused
    part_path = dest.with_name(dest.name + ".part")
    use_seg = (
        cfg.segmented
        and cfg.verify_checksum
        and bool(item.sha256)
        and not part_path.is_file()
        and item.size_bytes is not None
        and cfg.segment_count >= 2
        and item.size_bytes >= max(cfg.segment_min_bytes, cfg.segment_count)
    )
    last_err: Exception | None = None
    last_url: str | None = None
    made_net = False
    if_range: dict[str, str] = {}

    def _is_cooling(exc: BaseException | None) -> bool:
        return isinstance(exc, _e._Cooling) or (
            isinstance(exc, _e._SegmentFailedError) and isinstance(exc.__cause__, _e._Cooling)
        )

    def reset_buckets() -> None:
        if clear_seg:
            clear_seg(item.dest_path)
        if set_bucket:
            set_bucket(item.dest_path, 0)

    def discard_part() -> None:
        if accounting := _current():
            accounting.discard_path(part_path)
        part_path.unlink(missing_ok=True)

    def dl_seg(u: str | list[str], **kw):
        return _download_segmented(
            client,
            u,
            item,
            dest,
            cfg,
            cancel_event,
            set_bucket,
            add_bucket,
            clear_seg,
            if_range,
            health=health,
            **kw,
        )

    async def commit(part: Path) -> ValidationOutcome | None:
        out: ValidationOutcome | None = None
        if ctx := _transfer.get():
            ctx[1].mark(ctx[2], "VERIFYING")
        if validator is not None:
            vres = await _run_val(validator, part, item.variable_id)
            out = vres.status
            if out == "corrupt":
                _quarantine(part, "Readability check failed")
                raise _e._ReadabilityError(f"Readability failed: {vres.detail or 'corrupt'}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, dest)
        if accounting := _current():
            accounting.move([part], dest)
        if cfg.verify_checksum and item.sha256 and item.size_bytes:
            if accounting:
                accounting.discard_ranges(dest.with_name(dest.name + ".part.ranges"))
            RangeFile.cleanup(dest, item.size_bytes, item.sha256.lower())
        return out

    async def lookup_more(seen: set[str]) -> list[str]:
        nonlocal last_err
        extra: list[str] = []
        if ctx := _transfer.get():
            ctx[1].mark(ctx[2], "REFRESHING")
        lookups = []
        if cfg.fallback_node_lookup and stac is not None:
            lookups.append(
                stac.lookup_replica_urls(
                    item.project,
                    item.dataset_id,
                    item.filename,
                    exclude_urls=seen,
                    pid=item.pid,
                    expected_sha256=item.sha256,
                    expected_size=item.size_bytes,
                )
            )
        if item.project == "cmip6" and cfg.solr_fallback:
            lookups.append(
                lookup_solr_replicas(
                    item.filename,
                    expected_sha256=item.sha256,
                    expected_tracking_id=item.tracking_id,
                    exclude_urls=seen,
                    proxy=cfg.proxy,
                    http_client=client,
                )
            )
        for i, coro in enumerate(lookups):
            try:
                clean, _ = sanitize_download_urls(
                    await coro, filename=item.filename, allow_private=False
                )
                for u in clean:
                    if u not in seen:
                        seen.add(u)
                        extra.append(u)
            except (_e._CancelledError, asyncio.CancelledError):
                for rest in lookups[i + 1 :]:
                    rest.close()
                raise
            except Exception as exc:
                if last_err is None:
                    last_err = RuntimeError(str(exc)) if isinstance(exc, ValueError) else exc
        item.urls = list(dict.fromkeys([*item.urls, *extra]))
        return extra

    async def try_mirrors(ordered: list[str]) -> tuple[str | None, ValidationOutcome | None]:
        nonlocal last_err, last_url, made_net
        if not (
            use_seg
            and not part_path.is_file()
            and item.size_bytes is not None
            and len(ordered) >= 2
        ):
            return None, None
        distinct, seen_h = [], set()
        for cu in ordered:
            if health and health.is_penalized(cu):
                continue
            if (hk := HostHealthTracker._host(cu)) and hk not in seen_h:
                seen_h.add(hk)
                distinct.append(cu)
            if len(distinct) >= min(cfg.segment_count, 4):
                break
        if len(distinct) < 2 or any(_c._saved_segments(dest)):
            return None, None
        flags = await asyncio.gather(
            *(
                _probe_range(
                    client, u, item.size_bytes, require_exact_size=True, timeout=cfg.stall_seconds
                )
                for u in distinct
            )
        )
        rok = [u for u, ok in zip(distinct, flags, strict=True) if ok]
        if len(rok) < 2:
            return None, None
        _c._check_cancel(cancel_event)
        last_url = rok[0]
        discard_part()
        try:
            part, _, used = await dl_seg(rok, already_probed=True)
            return used[0], await commit(part)
        except (_e._CancelledError, asyncio.CancelledError, _e.MergeSpaceError):
            raise
        except Exception as exc:
            last_err = exc
            if not _is_cooling(exc):
                made_net = True
            if isinstance(exc, (_e._ChecksumError, _e._ReadabilityError)) or not (
                cfg.verify_checksum and item.sha256
            ):
                discard_part()
                _c._cleanup_segments(dest)
            reset_buckets()
            return None, None

    async def try_urls(cands: list[str]) -> tuple[str | None, ValidationOutcome | None]:
        nonlocal last_err, last_url, made_net
        ordered = health.rank_urls(cands) if health is not None else cands
        if health and ordered and (ctx := _transfer.get()):
            ctx[1].event(
                item,
                "ROUTE",
                selected=health._host(ordered[0]),
                ranking=health.evaluate(ordered),
                policy="health, throughput, original order",
            )
        if (mir := await try_mirrors(ordered))[0] is not None:
            return mir
        prev_u: str | None = None
        for url in ordered:
            if prev_u and url != prev_u and not (cfg.verify_checksum and item.sha256):
                discard_part()
                _c._cleanup_segments(dest)
                reset_buckets()
            prev_u, cc = url, False
            for att in range(cfg.max_retries + 1):
                _c._check_cancel(cancel_event)
                last_url, t0 = url, time.monotonic()
                try:
                    if use_seg and not part_path.is_file():
                        part, nb, _ = await dl_seg(url, close_conn=cc)
                    else:
                        part, nb = await _download_single(
                            client,
                            url,
                            item,
                            dest,
                            cfg,
                            cancel_event,
                            set_bucket,
                            add_bucket,
                            if_range,
                            close_conn=cc,
                        )
                    rd = await commit(part)
                    if health and nb > 0:
                        health.record_success(
                            url, 0 if cfg.rate_limit_kib else nb, max(time.monotonic() - t0, 1e-6)
                        )
                    return url, rd
                except (_e._CancelledError, asyncio.CancelledError, _e.MergeSpaceError):
                    raise
                except Exception as exc:
                    last_err = exc
                    cooling = _is_cooling(exc)
                    if not cooling:
                        made_net = True
                    cc = isinstance(exc, (httpx.RemoteProtocolError, _e._StallError))
                    if health and not cooling and _e._failure(exc)[0] != "HTTP_404":
                        health.record_failure(url, hard=_e._is_hard_host_error(exc))
                    if _e._is_non_retryable_http(exc) or isinstance(exc, _e._SegmentFailedError):
                        break
                    if att < cfg.max_retries:
                        await asyncio.sleep(min(0.5 * (2**att), 5.0))
        return None, None

    urls, _ = sanitize_download_urls(
        list(item.urls), filename=item.filename, allow_private=True, upgrade_http=False
    )
    seen = set(urls)
    pre_pen = (not urls) or (health is not None and all(health.is_penalized(u) for u in urls))
    can_lk = cfg.fallback_node_lookup or (item.project == "cmip6" and cfg.solr_fallback)
    checked = False
    if can_lk and pre_pen:
        checked = True
        urls.extend(await lookup_more(seen))
    used_url, rd = await try_urls(urls)
    if used_url is None and can_lk and not checked and (extra := await lookup_more(seen)):
        if not (cfg.verify_checksum and item.sha256):
            discard_part()
            _c._cleanup_segments(dest)
        reset_buckets()
        used_url, rd = await try_urls(extra)
    if used_url is not None:
        try:
            fp, fsha = dest, (item.sha256.lower() if item.sha256 else None)
            if pp is not None:
                try:
                    if ctx := _transfer.get():
                        ctx[1].mark(
                            item.model_copy(update={"processed_path": str(dest), "sha256": None}),
                            "VERIFYING",
                        )
                    fp = await pp.process(dest, item)
                    if not fp.resolve().is_relative_to(out_dir.resolve()):
                        raise ValueError(f"PostProcessor output escapes output_dir: {fp}")
                except BaseException:
                    dest.unlink(missing_ok=True)
                    if accounting := _current():
                        accounting.discard_path(dest)
                    raise
                fsha = await asyncio.to_thread(compute_sha256, fp)
            fsz = fp.stat().st_size
            if clear_seg:
                clear_seg(item.dest_path)
            if set_bucket:
                set_bucket(item.dest_path, item.size_bytes or fsz)
            return FileDownloadResult(
                filename=fp.name,
                dest_path=str(fp),
                planned_dest_path=item.dest_path,
                status="downloaded",
                bytes_downloaded=fsz,
                size_bytes=fsz if pp else (item.size_bytes or fsz),
                sha256=fsha,
                sha256_verified=bool(cfg.verify_checksum and item.sha256),
                source=item.source,
                url_used=used_url,
                readability=rd,
            )
        except (_e._CancelledError, asyncio.CancelledError):
            raise
        except Exception as exc:
            last_err = exc
    reset_buckets()
    et, ra = _e._failure(last_err)
    msg = f"{type(last_err).__name__}: {last_err}" if last_err else "All download attempts failed"
    return FileDownloadResult(
        filename=item.filename,
        dest_path=item.dest_path,
        planned_dest_path=item.dest_path,
        status="failed",
        bytes_downloaded=0,
        size_bytes=item.size_bytes,
        sha256=item.sha256,
        sha256_verified=False,
        cooled_only=bool(not made_net and _is_cooling(last_err)),
        source=item.source,
        url_used=last_url or (urls[0] if urls else None),
        error_type=et,
        retry_after=ra,
        error=msg,
    )
