from __future__ import annotations

import asyncio
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from cmipget.core.filesystem import default_cache_dir
from cmipget.discovery.catalog import (
    DEFAULT_CATALOG_TTL,
    CatalogCache,
    SubscriptionStore,
    diff_snapshots,
    load_cv,
    query_offline_cache,
    sync_cv,
)
from cmipget.discovery.cloud import CloudCatalogClient, _query_cached_db
from cmipget.discovery.requirements import matrix, search_rows
from cmipget.discovery.semantics import collect_semantic_hints, resolve_natural_terms
from cmipget.discovery.stac import ESGFStacClient
from cmipget.jobs.manager import (
    cancel_job,
    get_job,
    list_jobs,
    prune_jobs,
    read_job_report,
    start_job,
)
from cmipget.jobs.recovery import diagnose
from cmipget.models import (
    AuditReport,
    CloudProvider,
    CloudSearchResult,
    CloudStoreRecord,
    DownloadConfig,
    DownloadPlan,
    DownloadReport,
    ExportFormat,
    FacetResult,
    JobRecord,
    Layout,
    NodeName,
    Query,
    ResolvedTerm,
    SearchResult,
    SingleProject,
    VerifyReport,
)
from cmipget.output.citation import (
    CiteFormat,
    build_citations,
    export_lockfile,
    render_citations,
    reproduce_from_lockfile,
)
from cmipget.output.exporter import export_plan
from cmipget.output.postprocess import FileValidator, PostProcessor
from cmipget.output.report import report as build_acquisition_report
from cmipget.planning.planner import build_plan
from cmipget.transfer.cloud import materialize_cloud_store
from cmipget.transfer.common import FileCompleteCallback, ProgressCallback
from cmipget.transfer.health import HostHealthTracker, default_host_stats_path
from cmipget.transfer.mirrors import load_local_roots, load_mirror_rules
from cmipget.transfer.scheduler import download_plan
from cmipget.validation.diagnostics import doctor as run_doctor
from cmipget.validation.reconcile import reconcile as run_reconcile
from cmipget.validation.science import scientific_audit as run_scientific_audit
from cmipget.validation.verify import adopt_directory, verify_manifest


class CMIPClient:
    """Unified async + sync client for CMIP7 and CMIP6 discovery, planning, and downloads."""

    def __init__(
        self,
        *,
        node: NodeName = "auto",
        proxy: str | None = None,
        timeout: float = 20.0,
        mirrors: list[str] | None = None,
        local_roots: list[str] | None = None,
    ) -> None:
        self.node = node
        self.proxy = proxy
        self.timeout = timeout
        self.mirrors = list(mirrors) if mirrors is not None else None
        self.local_roots = list(local_roots) if local_roots is not None else None
        self._stac = ESGFStacClient(node=node, proxy=proxy, timeout=timeout)

    async def aclose(self) -> None:
        await self._stac.aclose()

    async def __aenter__(self) -> CMIPClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _resolve_config(self, config: DownloadConfig | None) -> DownloadConfig:
        cfg = config or DownloadConfig(node=self.node, proxy=self.proxy)
        upd = {
            **({"proxy": self.proxy} if cfg.proxy is None and self.proxy is not None else {}),
            **({"node": self.node} if cfg.node == "auto" and self.node != "auto" else {}),
        }
        return cfg.model_copy(update=upd) if upd else cfg

    async def facets(
        self,
        project: SingleProject = "cmip7",
        fields: list[str] | None = None,
        query: Query | None = None,
    ) -> FacetResult:
        return await self._stac.facets(project, fields=fields, query=query)

    async def _summaries(self, project: SingleProject) -> dict | None:
        try:
            return await self._stac.get_summaries(project)
        except Exception:
            return None

    async def resolve_terms(
        self, terms: list[str], project: SingleProject = "cmip7"
    ) -> list[ResolvedTerm]:
        return resolve_natural_terms(
            terms, project=project, summaries=await self._summaries(project)
        )

    async def search(self, query: Query) -> SearchResult:
        if query.requirements:
            return (await search_rows(query, self._stac.search))[0]
        return await self._stac.search(query)

    async def check(self, query: Query) -> SearchResult:
        if query.requirements:
            return (await search_rows(query, self._stac.search))[0]
        res = await self._stac.search(query.model_copy(update={"limit": min(query.limit, 5)}))
        if res.total_matched <= 0:
            return res
        seen = {(h.field, h.value, h.message) for h in res.hints}
        for proj in ("cmip7", "cmip6") if query.project == "all" else (query.project,):
            for h in collect_semantic_hints(query, proj, await self._summaries(proj)):
                if (key := (h.field, h.value, h.message)) not in seen:
                    res.hints.append(h)
                    seen.add(key)
        return res

    async def plan(
        self,
        query: Query,
        output_dir: str | Path = "./cmip_data",
        *,
        layout: Layout = "compact",
        max_total_gb: float | None = None,
        verify_existing: bool = True,
    ) -> DownloadPlan:
        if max_total_gb is not None and (not math.isfinite(max_total_gb) or max_total_gb < 0):
            raise ValueError(f"max_total_gb must be finite and >= 0, got {max_total_gb}")
        rules, roots = await asyncio.to_thread(
            lambda: (load_mirror_rules(self.mirrors), load_local_roots(self.local_roots))
        )
        self._stac.discovery_health.clear()
        coverage: list[dict] = []
        if query.requirements:
            search_res, coverage = await search_rows(query, self.search)
            projs = {r.get("project", query.project).lower() for r in query.requirements}
            p_val = next(iter(projs)) if len(projs) == 1 else "all"
            query = query.model_copy(update={"project": p_val})
        else:
            search_res = await self.search(query)
        plan = await asyncio.to_thread(
            build_plan,
            query,
            search_res,
            output_dir,
            layout=layout,
            max_total_gb=max_total_gb,
            verify_existing=verify_existing,
            mirrors=rules,
            local_roots=roots,
        )
        plan.coverage = coverage or matrix(query, plan.files)
        if not query.requirements and search_res.returned < search_res.total_matched:
            plan.notices.append(
                f"Matched {search_res.total_matched} datasets; planned the first "
                f"{search_res.returned} (--limit {query.limit}). "
                "Narrow filters or raise --limit to include the rest."
            )
        if not coverage and (not plan.files or any(c["status"] == "zero" for c in plan.coverage)):
            plan.notices.append("Zero hits. Review limits, filters and discovery health.")
        if coverage and (
            any(f.status == "download" and not f.urls for f in plan.files)
            or any(n.startswith("Skipped conflicting duplicate") for n in plan.notices)
        ):
            raise ValueError("Unusable URL or conflicting target in requirements")
        plan.discovery_health = {h: s.copy() for h, s in self._stac.discovery_health.items()}
        tr = HostHealthTracker(persist_path=default_host_stats_path())
        await asyncio.to_thread(tr.load)
        plan.download_health = {tr._host(u): tr.status(u) for f in plan.files for u in f.urls}
        plan.routes = {
            f.dest_path: tr.evaluate(f.urls) for f in plan.files if f.status == "download"
        }
        if (
            query.project == "cmip6"
            and plan.files_to_download > 0
            and plan.bytes_to_download >= 100 * 1024**2
            and not query.requirements
        ):
            def _cloud_hint() -> int:
                cdir = default_cache_dir() / "cloud"
                hits = 0
                for prov in ("gcs", "aws"):
                    cat = cdir / f"pangeo-cmip6-{prov}.csv.gz"
                    db = cdir / f"pangeo-cmip6-{prov}.sqlite"
                    if cat.is_file() and db.is_file():
                        try:
                            rows = _query_cached_db(db, cat.stat(), query)
                            if rows:
                                hits = max(hits, len(rows))
                        except Exception:
                            pass
                return hits

            if (cloud_hits := await asyncio.to_thread(_cloud_hint)) > 0:
                plan.notices.append(
                    f"Cloud routing tip: {cloud_hits} matching CMIP6 Zarr store(s) exist in the "
                    "local Pangeo cloud index (consider `cmipget cloud download` for regional/time "
                    "subsets)."
                )
        return plan

    async def download(
        self,
        plan: DownloadPlan,
        config: DownloadConfig | None = None,
        *,
        post_processor: PostProcessor | None = None,
        on_progress: ProgressCallback | None = None,
        on_file_complete: FileCompleteCallback | None = None,
        validator: FileValidator | None = None,
    ) -> DownloadReport:
        cfg = self._resolve_config(config)
        return await download_plan(
            plan,
            cfg,
            stac_client=self._stac,
            post_processor=post_processor,
            on_progress=on_progress,
            on_file_complete=on_file_complete,
            validator=validator,
        )

    async def search_cloud(
        self,
        query: Query,
        *,
        provider: CloudProvider = "all",
        refresh: bool = False,
        cache_dir: str | Path | None = None,
    ) -> CloudSearchResult:
        async with CloudCatalogClient(
            proxy=self.proxy,
            timeout=max(self.timeout, 60.0),
            cache_dir=cache_dir,
        ) as cloud:
            return await cloud.search(query, provider=provider, refresh=refresh)

    async def download_cloud_store(
        self,
        store: CloudStoreRecord,
        output_dir: str | Path = "./cmip_data",
        *,
        layout: Layout = "compact",
        years: str | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            materialize_cloud_store,
            store,
            output_dir,
            layout=layout,
            years=years,
            proxy=self.proxy,
        )

    def download_cloud_store_sync(
        self,
        store: CloudStoreRecord,
        output_dir: str | Path = "./cmip_data",
        *,
        layout: Layout = "compact",
        years: str | None = None,
    ) -> dict[str, Any]:
        return materialize_cloud_store(
            store, output_dir, layout=layout, years=years, proxy=self.proxy
        )

    def verify(
        self,
        path: str | Path,
        *,
        local_roots: list[str] | None = None,
        validator: FileValidator | None = None,
        validate_netcdf: bool = False,
        validate_cmd: str | None = None,
        size_only: bool = False,
    ) -> VerifyReport:
        roots = local_roots if local_roots is not None else self.local_roots
        return verify_manifest(
            path,
            local_roots=roots,
            validator=validator,
            validate_netcdf=validate_netcdf,
            validate_cmd=validate_cmd,
            size_only=size_only,
        )

    def adopt(
        self,
        output_dir: str | Path,
        *,
        urls_file: str | Path | None = None,
        project: SingleProject = "cmip6",
        layout: Layout = "compact",
        compute_checksums: bool = False,
    ) -> DownloadPlan:
        return adopt_directory(
            output_dir,
            urls_file=urls_file,
            project=project,
            layout=layout,
            local_roots=self.local_roots,
            mirror_rules=load_mirror_rules(self.mirrors),
            compute_checksums=compute_checksums,
        )

    async def audit(self, path: str | Path) -> AuditReport:
        return await self._stac.audit_manifest(path)

    def audit_sync(self, path: str | Path) -> AuditReport:
        return self._run_sync(lambda c: c.audit(path))

    def export(
        self,
        plan: DownloadPlan,
        fmt: ExportFormat = "urls",
        output_path: str | Path | None = None,
        batch_size: int | None = None,
        overwrite: bool = True,
    ) -> str:
        return export_plan(plan, fmt, output_path, batch_size=batch_size, overwrite=overwrite)

    def start_job(
        self,
        plan: DownloadPlan,
        config: DownloadConfig | None = None,
        *,
        jobs_dir: str | Path | None = None,
    ) -> JobRecord:
        cfg = self._resolve_config(config)
        return start_job(plan, cfg, jobs_dir=jobs_dir)

    def get_job(self, job_id: str, *, jobs_dir: str | Path | None = None) -> JobRecord:
        return get_job(job_id, jobs_dir=jobs_dir)

    def list_jobs(self, *, jobs_dir: str | Path | None = None) -> list[JobRecord]:
        return list_jobs(jobs_dir=jobs_dir)

    def cancel_job(self, job_id: str, *, jobs_dir: str | Path | None = None) -> JobRecord:
        return cancel_job(job_id, jobs_dir=jobs_dir)

    def read_job_report(self, job_id: str, *, jobs_dir: str | Path | None = None) -> dict | None:
        return read_job_report(job_id, jobs_dir=jobs_dir)

    def _run_sync(self, coro_factory: Any) -> Any:
        async def _runner() -> Any:
            async with CMIPClient(
                node=self.node,
                proxy=self.proxy,
                timeout=self.timeout,
                mirrors=self.mirrors,
                local_roots=self.local_roots,
            ) as c:
                return await coro_factory(c)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_runner())
        pool = ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(asyncio.run, _runner())
        try:
            return fut.result()
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            pool.shutdown(wait=True)

    def facets_sync(
        self,
        project: SingleProject = "cmip7",
        fields: list[str] | None = None,
        query: Query | None = None,
    ) -> FacetResult:
        return self._run_sync(lambda c: c.facets(project, fields=fields, query=query))

    def resolve_terms_sync(
        self,
        terms: list[str],
        project: SingleProject = "cmip7",
    ) -> list[ResolvedTerm]:
        return self._run_sync(lambda c: c.resolve_terms(terms, project=project))

    def search_sync(self, query: Query) -> SearchResult:
        return self._run_sync(lambda c: c.search(query))

    def check_sync(self, query: Query) -> SearchResult:
        return self._run_sync(lambda c: c.check(query))

    def plan_sync(
        self,
        query: Query,
        output_dir: str | Path = "./cmip_data",
        *,
        layout: Layout = "compact",
        max_total_gb: float | None = None,
        verify_existing: bool = True,
    ) -> DownloadPlan:
        return self._run_sync(
            lambda c: c.plan(
                query,
                output_dir,
                layout=layout,
                max_total_gb=max_total_gb,
                verify_existing=verify_existing,
            )
        )

    def download_sync(
        self,
        plan: DownloadPlan,
        config: DownloadConfig | None = None,
        *,
        post_processor: PostProcessor | None = None,
        on_progress: ProgressCallback | None = None,
        on_file_complete: FileCompleteCallback | None = None,
        validator: FileValidator | None = None,
    ) -> DownloadReport:
        return self._run_sync(
            lambda c: c.download(
                plan,
                config,
                post_processor=post_processor,
                on_progress=on_progress,
                on_file_complete=on_file_complete,
                validator=validator,
            )
        )

    def search_cloud_sync(
        self,
        query: Query,
        *,
        provider: CloudProvider = "all",
        refresh: bool = False,
        cache_dir: str | Path | None = None,
    ) -> CloudSearchResult:
        return self._run_sync(
            lambda c: c.search_cloud(
                query,
                provider=provider,
                refresh=refresh,
                cache_dir=cache_dir,
            )
        )

    async def cached_search(
        self,
        query: Query,
        *,
        refresh: bool = False,
        cache_dir: str | Path | None = None,
        ttl_seconds: int = DEFAULT_CATALOG_TTL,
    ) -> dict[str, Any]:
        cache = CatalogCache(
            Path(cache_dir) if cache_dir is not None else None, ttl_seconds=ttl_seconds
        )
        return await cache.get_or_fetch(query, self.search, node=self.node, refresh=refresh)

    async def sync_cv(
        self,
        project: SingleProject = "cmip7",
        *,
        cache_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        return await sync_cv(
            project,
            cache_dir=Path(cache_dir) if cache_dir is not None else None,
            proxy=self.proxy,
        )

    def load_cv(
        self, project: SingleProject = "cmip7", *, cache_dir: str | Path | None = None
    ) -> dict[str, Any] | None:
        return load_cv(project, cache_dir=Path(cache_dir) if cache_dir is not None else None)

    def offline_search(
        self,
        query: Query,
        *,
        cache_dir: str | Path | None = None,
        ttl_seconds: int = DEFAULT_CATALOG_TTL,
    ) -> dict[str, Any]:
        return query_offline_cache(
            query,
            cache_dir=Path(cache_dir) if cache_dir is not None else None,
            ttl_seconds=ttl_seconds,
        )

    async def check_subscriptions(
        self,
        *,
        names: list[str] | None = None,
        cache_dir: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        store = SubscriptionStore(Path(cache_dir) if cache_dir is not None else None)
        return await store.check(self.search, names=names)

    @staticmethod
    def diff_catalog_snapshots(prev: dict[str, Any], curr: dict[str, Any]) -> dict[str, Any]:
        return diff_snapshots(prev, curr)

    def scientific_audit(
        self,
        path: str | Path,
        *,
        local_roots: list[str] | None = None,
        expected: dict[str, set[str]] | None = None,
    ) -> dict[str, Any]:
        roots = local_roots if local_roots is not None else self.local_roots
        return run_scientific_audit(path, local_roots=roots, expected=expected)

    def reconcile(
        self,
        paths: list[str | Path],
        plans: list[str | Path],
        *,
        scientific: bool = False,
    ) -> dict[str, Any]:
        return run_reconcile(paths, plans, scientific=scientific)

    def report(self, path: str | Path, *, plan_id: str | None = None) -> dict[str, Any]:
        return build_acquisition_report(Path(path), plan_id)

    async def doctor(
        self, path: str | Path = ".", *, plan_id: str | None = None, offline: bool = False
    ) -> dict[str, Any]:
        return await run_doctor(Path(path), plan_id, offline, proxy=self.proxy)

    def doctor_sync(
        self, path: str | Path = ".", *, plan_id: str | None = None, offline: bool = False
    ) -> dict[str, Any]:
        return self._run_sync(lambda c: c.doctor(path, plan_id=plan_id, offline=offline))

    def diagnose(self, path: str | Path) -> dict[str, Any]:
        return diagnose(path)

    def prune_jobs(
        self,
        *,
        jobs_dir: str | Path | None = None,
        older_than_days: float = 14.0,
        clean_orphans: bool = False,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        return prune_jobs(
            Path(jobs_dir) if jobs_dir is not None else None,
            older_than_days=older_than_days,
            clean_orphans=clean_orphans,
            dry_run=dry_run,
        )

    def cite(
        self,
        target: str | Path | DownloadPlan,
        *,
        fmt: CiteFormat | None = None,
        lock_output: str | Path | None = None,
    ) -> dict[str, Any] | str:
        if lock_output is not None:
            export_lockfile(target, output_path=lock_output)
        data = build_citations(target)
        return render_citations(data, fmt) if fmt is not None else data

    def export_lockfile(
        self,
        target: str | Path | DownloadPlan,
        *,
        output_path: str | Path | None = None,
    ) -> dict[str, Any]:
        return export_lockfile(target, output_path=output_path)

    async def reproduce(
        self,
        lockfile: str | Path,
        output_dir: str | Path = "./cmip_data",
        *,
        layout: Layout | None = None,
        max_total_gb: float | None = 10.0,
        verify_existing: bool = True,
        allow_retracted: bool = False,
    ) -> DownloadPlan:
        rules, roots = await asyncio.to_thread(
            lambda: (load_mirror_rules(self.mirrors), load_local_roots(self.local_roots))
        )
        return await reproduce_from_lockfile(
            lockfile,
            output_dir,
            stac_client=self._stac,
            layout=layout,
            max_total_gb=max_total_gb,
            verify_existing=verify_existing,
            mirrors=rules,
            local_roots=roots,
            allow_retracted=allow_retracted,
        )

    def reproduce_sync(
        self,
        lockfile: str | Path,
        output_dir: str | Path = "./cmip_data",
        *,
        layout: Layout | None = None,
        max_total_gb: float | None = 10.0,
        verify_existing: bool = True,
        allow_retracted: bool = False,
    ) -> DownloadPlan:
        return self._run_sync(
            lambda c: c.reproduce(
                lockfile,
                output_dir=output_dir,
                layout=layout,
                max_total_gb=max_total_gb,
                verify_existing=verify_existing,
                allow_retracted=allow_retracted,
            )
        )
