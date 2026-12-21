from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from cmipget.discovery.cloud import CloudCatalogClient
from cmipget.discovery.requirements import matrix, search_rows
from cmipget.discovery.semantics import collect_semantic_hints, resolve_natural_terms
from cmipget.discovery.stac import ESGFStacClient
from cmipget.jobs.manager import cancel_job, get_job, list_jobs, read_job_report, start_job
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
from cmipget.output.exporter import export_plan
from cmipget.output.postprocess import FileValidator, PostProcessor
from cmipget.planning.planner import build_plan
from cmipget.transfer.cloud import materialize_cloud_store
from cmipget.transfer.common import FileCompleteCallback, ProgressCallback
from cmipget.transfer.health import HostHealthTracker, default_host_stats_path
from cmipget.transfer.mirrors import load_local_roots, load_mirror_rules
from cmipget.transfer.scheduler import download_plan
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
        updates: dict[str, Any] = {}
        if cfg.proxy is None and self.proxy is not None:
            updates["proxy"] = self.proxy
        if cfg.node == "auto" and self.node != "auto":
            updates["node"] = self.node
        return cfg.model_copy(update=updates) if updates else cfg

    async def facets(
        self,
        project: SingleProject = "cmip7",
        fields: list[str] | None = None,
        query: Query | None = None,
    ) -> FacetResult:
        return await self._stac.facets(project, fields=fields, query=query)

    async def resolve_terms(
        self,
        terms: list[str],
        project: SingleProject = "cmip7",
    ) -> list[ResolvedTerm]:
        try:
            summaries = await self._stac.get_summaries(project)
        except Exception:
            summaries = None
        return resolve_natural_terms(terms, project=project, summaries=summaries)

    async def search(self, query: Query) -> SearchResult:
        if query.requirements:
            result, _ = await search_rows(query, self._stac.search)
            return result
        return await self._stac.search(query)

    async def check(self, query: Query) -> SearchResult:
        probe = query.model_copy(update={"limit": min(query.limit, 5)})
        res = await self._stac.search(probe)
        if res.total_matched > 0:
            targets: list[SingleProject] = (
                ["cmip7", "cmip6"] if query.project == "all" else [query.project]
            )
            extra_hints = []
            for proj in targets:
                try:
                    sums = await self._stac.get_summaries(proj)
                except Exception:
                    sums = None
                extra_hints.extend(collect_semantic_hints(query, proj, sums))
            if extra_hints:
                seen = {(h.field, h.value, h.message) for h in res.hints}
                for h in extra_hints:
                    key = (h.field, h.value, h.message)
                    if key not in seen:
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
        # Validate fail-fast before issuing remote STAC/THREDDS network requests.
        if max_total_gb is not None and max_total_gb < 0:
            raise ValueError(f"max_total_gb must be >= 0, got {max_total_gb}")

        def _load_opts() -> tuple[Any, list[Path]]:
            return load_mirror_rules(self.mirrors), load_local_roots(self.local_roots)

        rules, roots = await asyncio.to_thread(_load_opts)
        self._stac.discovery_health.clear()
        coverage = []
        if query.requirements:
            search_res, coverage = await search_rows(query, self.search)
            projects = {r.get("project", query.project).lower() for r in query.requirements}
            query = query.model_copy(
                update={"project": next(iter(projects)) if len(projects) == 1 else "all"}
            )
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
        if not coverage and (not plan.files or any(c["status"] == "zero" for c in plan.coverage)):
            plan.notices.append("Zero hits. Review limits, filters and discovery health.")
        if coverage and (
            any(f.status == "download" and not f.urls for f in plan.files)
            or any(n.startswith("Skipped conflicting duplicate") for n in plan.notices)
        ):
            raise ValueError("Unusable URL or conflicting target in requirements")
        plan.discovery_health = {
            host: stats.copy() for host, stats in self._stac.discovery_health.items()
        }
        tracker = HostHealthTracker(persist_path=default_host_stats_path())
        await asyncio.to_thread(tracker.load)
        plan.download_health = {
            tracker._host(u): tracker.status(u) for f in plan.files for u in f.urls
        }
        plan.routes = {
            f.dest_path: tracker.evaluate(f.urls) for f in plan.files if f.status == "download"
        }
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
    ) -> str:
        return export_plan(plan, fmt, output_path, batch_size=batch_size)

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

        return asyncio.run(_runner())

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
