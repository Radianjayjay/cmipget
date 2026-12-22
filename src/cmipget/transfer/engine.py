from __future__ import annotations

import asyncio
import inspect
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from cmipget.core.security import sanitize_download_urls
from cmipget.discovery.solr import lookup_solr_replicas
from cmipget.discovery.stac import ESGFStacClient
from cmipget.jobs.journal import fingerprint
from cmipget.models import (
    DownloadConfig,
    FileDownloadResult,
    PlannedFile,
    ValidationOutcome,
)
from cmipget.output.postprocess import (
    FileValidator,
    PostProcessor,
)
from cmipget.transfer.bandwidth import _transfer
from cmipget.transfer.common import (
    _assert_not_symlink,
    _check_cancel,
    _cleanup_segments,
    _saved_segments,
)
from cmipget.transfer.errors import (
    MergeSpaceError,
    _CancelledError,
    _ChecksumError,
    _ReadabilityError,
    _SegmentFailedError,
)
from cmipget.transfer.health import HostHealthTracker
from cmipget.transfer.http import _download_single, _quarantine
from cmipget.transfer.ranges import RangeFile
from cmipget.transfer.retry import _failure, _is_hard_host_error, _is_non_retryable_http
from cmipget.transfer.segmented import _download_segmented, _probe_range
from cmipget.validation.checksum import compute_sha256


async def _reuse_local(
    item, dest, out_dir, config, post_processor, validator
) -> FileDownloadResult | None:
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

    return None


@dataclass
class _FileTransfer:
    """Mutable state shared only by attempts for one destination."""

    client: httpx.AsyncClient
    out_dir: Path
    item: PlannedFile
    config: DownloadConfig
    stac_client: ESGFStacClient | None
    post_processor: PostProcessor | None
    cancel_event: asyncio.Event | None
    set_bucket: Callable[[str, int], None] | None
    add_bucket: Callable[[str, int], None] | None
    clear_segments_buckets: Callable[[str], None] | None
    health: HostHealthTracker | None = None
    validator: FileValidator | None = None

    dest: Path = field(init=False)
    use_segmented: bool = field(init=False)
    last_err: Exception | None = field(default=None, init=False)
    last_url_tried: str | None = field(default=None, init=False)
    if_range_cache: dict[str, str] = field(default_factory=dict, init=False)

    def __post_init__(self):
        self.dest = Path(self.item.dest_path)
        self.use_segmented = (
            self.config.segmented
            and self.config.verify_checksum
            and bool(self.item.sha256)
            and not self.dest.with_name(self.dest.name + ".part").is_file()
            and self.item.size_bytes is not None
            and self.item.size_bytes
            >= max(self.config.segment_min_bytes, self.config.segment_count)
            and self.config.segment_count >= 2
        )

    def _reset_item_buckets(self) -> None:
        if self.clear_segments_buckets is not None:
            self.clear_segments_buckets(self.item.dest_path)
        if self.set_bucket is not None:
            self.set_bucket(self.item.dest_path, 0)

    async def _validate_and_commit(self, part: Path) -> ValidationOutcome | None:
        outcome: ValidationOutcome | None = None
        if ctx := _transfer.get():
            _, journal, current = ctx
            journal.mark(current, "VERIFYING")
        if self.validator is not None:
            if inspect.iscoroutinefunction(self.validator):
                vres = await self.validator(part, self.item.variable_id)
            else:
                raw_res = await asyncio.to_thread(self.validator, part, self.item.variable_id)
                vres = await raw_res if inspect.isawaitable(raw_res) else raw_res
            outcome = vres.status
            if outcome == "corrupt":
                _quarantine(part, "Readability check failed")
                raise _ReadabilityError(
                    f"Readability validation failed: {vres.detail or 'corrupt'}"
                )
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, self.dest)
        if self.config.verify_checksum and self.item.sha256 and self.item.size_bytes:
            RangeFile.cleanup(self.dest, self.item.size_bytes, self.item.sha256.lower())
        return outcome

    async def lookup_more_replicas(self, seen: set[str]) -> list[str]:
        extra: list[str] = []
        if ctx := _transfer.get():
            _, journal, current = ctx
            journal.mark(current, "REFRESHING")
        if self.config.fallback_node_lookup and self.stac_client is not None:
            try:
                stac_urls = await self.stac_client.lookup_replica_urls(
                    self.item.project,
                    self.item.dataset_id,
                    self.item.filename,
                    exclude_urls=seen,
                    pid=self.item.pid,
                    expected_sha256=self.item.sha256,
                    expected_size=self.item.size_bytes,
                )
                clean_s, _ = sanitize_download_urls(
                    stac_urls, filename=self.item.filename, allow_private=True
                )
                for u in clean_s:
                    if u not in seen:
                        seen.add(u)
                        extra.append(u)
            except (_CancelledError, asyncio.CancelledError):
                raise
            except Exception as exc:
                self.last_err = exc
        if self.item.project == "cmip6" and self.config.solr_fallback:
            try:
                solr_urls = await lookup_solr_replicas(
                    self.item.filename,
                    expected_sha256=self.item.sha256,
                    expected_tracking_id=self.item.tracking_id,
                    exclude_urls=seen,
                    proxy=self.config.proxy,
                    http_client=self.client,
                )
                clean_r, _ = sanitize_download_urls(
                    solr_urls, filename=self.item.filename, allow_private=True
                )
                for u in clean_r:
                    if u not in seen:
                        seen.add(u)
                        extra.append(u)
            except (_CancelledError, asyncio.CancelledError):
                raise
            except Exception as exc:
                self.last_err = exc
        self.item.urls = list(dict.fromkeys([*self.item.urls, *extra]))
        return extra

    async def _try_mirrors(self, ordered: list[str]) -> tuple[str | None, ValidationOutcome | None]:
        if (
            self.use_segmented
            and self.config.verify_checksum
            and self.item.sha256
            and self.item.size_bytes is not None
            and len(ordered) >= 2
        ):
            distinct: list[str] = []
            seen_hosts: set[str] = set()
            for cu in ordered:
                if self.health is not None and self.health.is_penalized(cu):
                    continue
                hk = HostHealthTracker._host(cu)
                if hk and hk not in seen_hosts:
                    seen_hosts.add(hk)
                    distinct.append(cu)
                if len(distinct) >= min(self.config.segment_count, 4):
                    break
            if len(distinct) >= 2 and not any(_saved_segments(self.dest)):
                flags = await asyncio.gather(
                    *(
                        _probe_range(
                            self.client,
                            u,
                            self.item.size_bytes,
                            require_exact_size=True,
                            timeout=self.config.stall_seconds,
                        )
                        for u in distinct
                    )
                )
                range_ok = [u for u, ok in zip(distinct, flags, strict=True) if ok]
                if len(range_ok) >= 2:
                    _check_cancel(self.cancel_event)
                    self.last_url_tried = range_ok[0]
                    self.dest.with_name(self.dest.name + ".part").unlink(missing_ok=True)
                    try:
                        part, _nb, used = await _download_segmented(
                            self.client,
                            range_ok,
                            self.item,
                            self.dest,
                            self.config,
                            self.cancel_event,
                            self.set_bucket,
                            self.add_bucket,
                            self.clear_segments_buckets,
                            self.if_range_cache,
                            already_probed=True,
                            health=self.health,
                        )
                        return used[0], await self._validate_and_commit(part)
                    except (_CancelledError, asyncio.CancelledError, MergeSpaceError):
                        raise
                    except Exception as exc:
                        self.last_err = exc
                        self.dest.with_name(self.dest.name + ".part").unlink(missing_ok=True)
                        if isinstance(exc, (_ChecksumError, _ReadabilityError)):
                            _cleanup_segments(self.dest)
                        self._reset_item_buckets()

        return None, None

    async def _fetch(self, url: str) -> tuple[Path, int]:
        if self.use_segmented:
            part, net_bytes, _ = await _download_segmented(
                self.client,
                url,
                self.item,
                self.dest,
                self.config,
                self.cancel_event,
                self.set_bucket,
                self.add_bucket,
                self.clear_segments_buckets,
                self.if_range_cache,
                health=self.health,
            )
        else:
            part, net_bytes = await _download_single(
                self.client,
                url,
                self.item,
                self.dest,
                self.config,
                self.cancel_event,
                self.set_bucket,
                self.add_bucket,
                self.if_range_cache,
            )

        return part, net_bytes

    async def try_urls(self, candidates: list[str]) -> tuple[str | None, ValidationOutcome | None]:
        ordered = self.health.rank_urls(candidates) if self.health is not None else candidates
        if self.health and ordered and (ctx := _transfer.get()):
            ctx[1].event(
                self.item,
                "ROUTE",
                selected=self.health._host(ordered[0]),
                ranking=self.health.evaluate(ordered),
                policy="health, throughput, original order",
            )

        used, check = await self._try_mirrors(ordered)
        if used is not None:
            return used, check
        prev_url: str | None = None
        for url in ordered:
            # Clean stale .part / .seg bytes before switching replicas to avoid corrupt stitches
            if (
                prev_url is not None
                and url != prev_url
                and not (self.config.verify_checksum and self.item.sha256)
            ):
                self.dest.with_name(self.dest.name + ".part").unlink(missing_ok=True)
                _cleanup_segments(self.dest)
                self._reset_item_buckets()
            prev_url = url

            for attempt in range(self.config.max_retries + 1):
                _check_cancel(self.cancel_event)
                self.last_url_tried = url
                t0 = time.monotonic()
                try:
                    part, net_bytes = await self._fetch(url)
                    readability = await self._validate_and_commit(part)
                    if self.health is not None and net_bytes > 0:
                        self.health.record_success(
                            url,
                            0 if self.config.rate_limit_kib else net_bytes,
                            max(time.monotonic() - t0, 1e-6),
                        )
                    return url, readability
                except (_CancelledError, asyncio.CancelledError, MergeSpaceError):
                    raise
                except Exception as exc:
                    self.last_err = exc
                    if self.health is not None and _failure(exc)[0] != "HTTP_404":
                        self.health.record_failure(url, hard=_is_hard_host_error(exc))
                    if _is_non_retryable_http(exc) or isinstance(exc, _SegmentFailedError):
                        break
                    if attempt < self.config.max_retries:
                        await asyncio.sleep(min(0.5 * (2**attempt), 5.0))
        return None, None

    async def _finish(self, used_url, readability) -> FileDownloadResult:
        final_path = self.dest
        final_sha = self.item.sha256.lower() if self.item.sha256 else None
        if self.post_processor is not None:
            try:
                if ctx := _transfer.get():
                    _, journal, _ = ctx
                    # A crash during processing leaves an artifact of unknown identity.
                    journal.mark(
                        self.item.model_copy(
                            update={"processed_path": str(self.dest), "sha256": None}
                        ),
                        "VERIFYING",
                    )
                final_path = await self.post_processor.process(self.dest, self.item)
                if not final_path.resolve().is_relative_to(self.out_dir.resolve()):
                    raise ValueError(f"PostProcessor output escapes output_dir: {final_path}")
            except BaseException:
                self.dest.unlink(missing_ok=True)
                raise
            final_sha = await asyncio.to_thread(compute_sha256, final_path)
        final_size = final_path.stat().st_size
        if self.clear_segments_buckets is not None:
            self.clear_segments_buckets(self.item.dest_path)
        if self.set_bucket is not None:
            self.set_bucket(self.item.dest_path, self.item.size_bytes or final_size)
        return FileDownloadResult(
            filename=final_path.name,
            dest_path=str(final_path),
            planned_dest_path=self.item.dest_path,
            status="downloaded",
            bytes_downloaded=final_size,
            size_bytes=final_size if self.post_processor else (self.item.size_bytes or final_size),
            sha256=final_sha,
            sha256_verified=bool(self.config.verify_checksum and final_sha is not None),
            source=self.item.source,
            url_used=used_url,
            readability=readability,
        )

    async def run(self) -> FileDownloadResult:
        urls, _ = sanitize_download_urls(
            list(self.item.urls), filename=self.item.filename, allow_private=True
        )

        seen_urls = set(urls)
        pre_penalized = (not urls) or (
            self.health is not None and all(self.health.is_penalized(u) for u in urls)
        )
        can_lookup = self.config.fallback_node_lookup or (
            self.item.project == "cmip6" and self.config.solr_fallback
        )
        extra_checked = False
        if can_lookup and pre_penalized:
            extra_checked = True
            urls.extend(await self.lookup_more_replicas(seen_urls))

        used_url, readability = await self.try_urls(urls)
        if used_url is None and can_lookup and not extra_checked:
            extra_urls = await self.lookup_more_replicas(seen_urls)
            if extra_urls:
                if not (self.config.verify_checksum and self.item.sha256):
                    self.dest.with_name(self.dest.name + ".part").unlink(missing_ok=True)
                    _cleanup_segments(self.dest)
                self._reset_item_buckets()
                used_url, readability = await self.try_urls(extra_urls)

        if used_url is not None:
            try:
                return await self._finish(used_url, readability)
            except (_CancelledError, asyncio.CancelledError):
                raise
            except Exception as exc:
                self.last_err = exc

        self._reset_item_buckets()
        return FileDownloadResult(
            filename=self.item.filename,
            dest_path=self.item.dest_path,
            planned_dest_path=self.item.dest_path,
            status="failed",
            bytes_downloaded=0,
            size_bytes=self.item.size_bytes,
            sha256=self.item.sha256,
            sha256_verified=False,
            source=self.item.source,
            url_used=self.last_url_tried or (urls[0] if urls else None),
            error_type=_failure(self.last_err)[0],
            retry_after=_failure(self.last_err)[1],
            error=f"{type(self.last_err).__name__}: {self.last_err}"
            if self.last_err
            else "All download attempts failed",
        )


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

    reused = await _reuse_local(item, dest, out_dir, config, post_processor, validator)
    if reused is not None:
        return reused
    return await _FileTransfer(
        client,
        out_dir,
        item,
        config,
        stac_client,
        post_processor,
        cancel_event,
        set_bucket,
        add_bucket,
        clear_segments_buckets,
        health,
        validator,
    ).run()
