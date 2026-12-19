from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

import httpx

from cmipget import operations
from cmipget.diagnostics import doctor
from cmipget.jobs import control
from cmipget.planner import reconcile
from cmipget.recovery import diagnose, repair_plan
from cmipget.report import report
from cmipget.science import scientific_audit

try:
    from mcp.server import MCPServer
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x fallback
    from mcp.server.fastmcp import Context  # type: ignore[attr-defined,no-redef]
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[attr-defined,no-redef]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef]

from cmipget.client import CMIPClient
from cmipget.models import (
    CloudProvider,
    DownloadConfig,
    DownloadPlan,
    ExportFormat,
    Layout,
    NodeName,
    Project,
    Query,
    SingleProject,
)
from cmipget.requirements import read_requirements

_WORKFLOW = """Respond in the user's language. Work on the MCP server's filesystem.
For status, call get_download_status. For existing files, use verify_local_files,
audit_scientific_data (local) or audit_local_files (online). For a stalled job,
read authorization and handoff, then diagnose_download. Preview repair_download
with dry_run=True. Never start another writer for the same directory.
For new data, use resolve_terms, list_facets and search_datasets as needed.
Stop after the requested search, plan or export. Never silently switch projects,
experiments, members, grids or branding. For cloud discovery use search_cloud_mirrors.
Before any new transfer, call plan_download. Check coverage, bytes_to_download,
disk_ok, exceeds_limit, warnings, notices and hints. Resolve ambiguities first.
Stop on insufficient_disk_space. Obtain explicit approval for unknown sizes,
confirmation_required, or transfers above 10 GB. Never bypass a lower user limit.
For exact replay use freeze_plan=True. Show plan_id and the reviewed scope.
After user approval, use cmipget plan approve ID on the same host and job store,
then run_approved_plan(plan_id). MCP cannot approve a plan. Direct download_datasets
and start_download_job repeat discovery. Prefer background jobs for multi-GB runs.
Track job_id with get_download_status until terminal. Verify with verify_local_files.
Report paths, downloaded/skipped/failed counts, missing checksums and provenance.
Distinguish a submitted job from verified files."""

mcp = MCPServer("cmipget", instructions=_WORKFLOW)


@contextmanager
def _tool_errors() -> Iterator[None]:
    """Surface actionable domain/input errors to MCP clients instead of generic crashes."""
    try:
        yield
    except ToolError:
        raise
    except (
        sqlite3.Error,
        ValueError,
        FileNotFoundError,
        RuntimeError,
        json.JSONDecodeError,
        OSError,
        httpx.HTTPError,
        ImportError,
    ) as exc:
        raise ToolError(str(exc)) from exc


def _normalize_str_list(
    items: list[str] | str | None,
    *,
    split_pathsep: bool = False,
) -> list[str] | None:
    if items is None:
        return None
    if isinstance(items, str):
        raw_parts = items.split(os.pathsep) if split_pathsep else [items]
        parsed = [s.strip() for chunk in raw_parts for s in chunk.split(",")]
        if all(p == "" for p in parsed):
            raise ValueError("Empty specification string.")
        return [p for p in parsed if p]
    cleaned = [str(s).strip() for s in items if str(s).strip()]
    return cleaned or None


def _make_query(
    project: Project = "cmip7",
    source_id: list[str] | str | None = None,
    experiment_id: list[str] | str | None = None,
    variable_id: list[str] | str | None = None,
    frequency: list[str] | str | None = None,
    realm: list[str] | str | None = None,
    branding_suffix: list[str] | str | None = None,
    region: list[str] | str | None = None,
    table_id: list[str] | str | None = None,
    variant_label: list[str] | str | None = None,
    grid_label: list[str] | str | None = None,
    activity_id: list[str] | str | None = None,
    institution_id: list[str] | str | None = None,
    years: str | None = None,
    one_member: bool = False,
    probe_missing: bool = False,
    require_complete: bool = False,
    with_cell_measures: bool = False,
    solr_search: bool = False,
    limit: int = 50,
) -> Query:
    return Query.model_validate(
        dict(
            project=project,
            source_id=source_id or [],
            experiment_id=experiment_id or [],
            variable_id=variable_id or [],
            frequency=frequency or [],
            realm=realm or [],
            branding_suffix=branding_suffix or [],
            region=region or [],
            table_id=table_id or [],
            variant_label=variant_label or [],
            grid_label=grid_label or [],
            activity_id=activity_id or [],
            institution_id=institution_id or [],
            years=years,
            one_member=one_member,
            probe_missing=probe_missing,
            require_complete=require_complete,
            with_cell_measures=with_cell_measures,
            solr_search=solr_search,
            limit=limit,
        )
    )


async def _plan_and_guard(
    client: CMIPClient,
    q: Query,
    *,
    output_dir: str,
    layout: Layout,
    max_total_gb: float,
    confirm_large: bool,
    concurrency: int,
    segmented: bool,
    segment_count: int,
    verify_checksum: bool,
    solr_fallback: bool,
    proxy: str | None,
    node: NodeName,
) -> tuple[DownloadConfig, DownloadPlan, dict[str, Any] | None]:
    if max_total_gb < 0:
        raise ValueError(f"max_total_gb must be >= 0, got {max_total_gb}")
    cfg = DownloadConfig(
        node=node,
        concurrency=concurrency,
        proxy=proxy,
        segmented=segmented,
        segment_count=segment_count,
        verify_checksum=verify_checksum,
        solr_fallback=solr_fallback,
    )
    plan = await client.plan(
        q,
        output_dir=output_dir,
        layout=layout,
        max_total_gb=None if confirm_large else max_total_gb,
        verify_existing=verify_checksum,
    )
    try:
        plan.check_coverage()
    except ValueError:
        return (
            cfg,
            plan,
            {"status": "incomplete_requirements", "plan": plan.model_dump(mode="json")},
        )
    if plan.files_to_download > 0 and not plan.disk_ok:
        return (
            cfg,
            plan,
            {
                "status": "insufficient_disk_space",
                "plan": plan.model_dump(mode="json"),
            },
        )
    if plan.exceeds_limit:
        return (
            cfg,
            plan,
            {
                "status": "confirmation_required",
                "reason": plan.confirmation_reason()
                + " Confirm before setting confirm_large=True.",
                "plan": plan.model_dump(mode="json"),
            },
        )
    return cfg, plan, None


@mcp.tool()
async def list_facets(
    project: SingleProject = "cmip7",
    fields: list[str] | None = None,
    source_id: list[str] | str | None = None,
    experiment_id: list[str] | str | None = None,
    variable_id: list[str] | str | None = None,
    frequency: list[str] | str | None = None,
    realm: list[str] | str | None = None,
    table_id: list[str] | str | None = None,
    proxy: str | None = None,
    node: NodeName = "auto",
) -> dict[str, Any]:
    """List available CMIP7/CMIP6 models, experiments, variables, or frequencies."""
    with _tool_errors():
        q = _make_query(
            project=project,
            source_id=source_id,
            experiment_id=experiment_id,
            variable_id=variable_id,
            frequency=frequency,
            realm=realm,
            table_id=table_id,
        )
        async with CMIPClient(node=node, proxy=proxy) as client:
            res = await client.facets(project=project, fields=fields, query=q)
        return res.model_dump(mode="json")


@mcp.tool()
async def resolve_terms(
    terms: list[str],
    project: SingleProject = "cmip7",
    proxy: str | None = None,
    node: NodeName = "auto",
) -> dict[str, Any]:
    """Resolve Chinese/English climate phrases or typos to CMIP7/CMIP6 facet IDs."""
    with _tool_errors():
        async with CMIPClient(node=node, proxy=proxy) as client:
            resolved = await client.resolve_terms(terms, project=project)
        return {"project": project, "resolved": [r.model_dump(mode="json") for r in resolved]}


@mcp.tool()
async def search_datasets(
    project: Project = "cmip7",
    source_id: list[str] | str | None = None,
    experiment_id: list[str] | str | None = None,
    variable_id: list[str] | str | None = None,
    frequency: list[str] | str | None = None,
    realm: list[str] | str | None = None,
    branding_suffix: list[str] | str | None = None,
    region: list[str] | str | None = None,
    table_id: list[str] | str | None = None,
    variant_label: list[str] | str | None = None,
    grid_label: list[str] | str | None = None,
    activity_id: list[str] | str | None = None,
    institution_id: list[str] | str | None = None,
    years: str | None = None,
    one_member: bool = False,
    probe_missing: bool = False,
    require_complete: bool = False,
    with_cell_measures: bool = False,
    solr_search: bool = False,
    limit: int = 50,
    proxy: str | None = None,
    node: NodeName = "auto",
) -> dict[str, Any]:
    """Search ESGF-NG STAC for CMIP7/CMIP6 datasets with ambiguity & cross-gen hints."""
    with _tool_errors():
        q = _make_query(
            project=project,
            source_id=source_id,
            experiment_id=experiment_id,
            variable_id=variable_id,
            frequency=frequency,
            realm=realm,
            branding_suffix=branding_suffix,
            region=region,
            table_id=table_id,
            variant_label=variant_label,
            grid_label=grid_label,
            activity_id=activity_id,
            institution_id=institution_id,
            years=years,
            one_member=one_member,
            probe_missing=probe_missing,
            require_complete=require_complete,
            with_cell_measures=with_cell_measures,
            solr_search=solr_search,
            limit=limit,
        )
        async with CMIPClient(node=node, proxy=proxy) as client:
            res = await client.search(q)
        return res.model_dump(mode="json")


@mcp.tool()
async def plan_download(
    output_dir: str = "./cmip_data",
    project: Project = "cmip7",
    source_id: list[str] | str | None = None,
    experiment_id: list[str] | str | None = None,
    variable_id: list[str] | str | None = None,
    frequency: list[str] | str | None = None,
    realm: list[str] | str | None = None,
    branding_suffix: list[str] | str | None = None,
    region: list[str] | str | None = None,
    table_id: list[str] | str | None = None,
    variant_label: list[str] | str | None = None,
    grid_label: list[str] | str | None = None,
    activity_id: list[str] | str | None = None,
    institution_id: list[str] | str | None = None,
    years: str | None = None,
    one_member: bool = False,
    probe_missing: bool = False,
    require_complete: bool = False,
    with_cell_measures: bool = False,
    solr_search: bool = False,
    limit: int = 50,
    layout: Layout = "compact",
    max_total_gb: float = 10.0,
    mirrors: list[str] | str | None = None,
    local_roots: list[str] | str | None = None,
    proxy: str | None = None,
    node: NodeName = "auto",
    requirements: str | None = None,
    freeze_plan: bool = False,
) -> dict[str, Any]:
    """Estimate files, bytes, disk and ambiguity without downloading data.

    Pass requirements as a server-side CSV path. freeze_plan=True saves the exact
    selection and adds plan_id to the flat result. Approval is a separate CLI step.
    """
    with _tool_errors():
        q = _make_query(
            project=project,
            source_id=source_id,
            experiment_id=experiment_id,
            variable_id=variable_id,
            frequency=frequency,
            realm=realm,
            branding_suffix=branding_suffix,
            region=region,
            table_id=table_id,
            variant_label=variant_label,
            grid_label=grid_label,
            activity_id=activity_id,
            institution_id=institution_id,
            years=years,
            one_member=one_member,
            probe_missing=probe_missing,
            require_complete=require_complete,
            with_cell_measures=with_cell_measures,
            solr_search=solr_search,
            limit=limit,
        )
        if requirements:
            q.requirements = read_requirements(requirements)
        async with CMIPClient(
            node=node,
            proxy=proxy,
            mirrors=_normalize_str_list(mirrors),
            local_roots=_normalize_str_list(local_roots, split_pathsep=True),
        ) as client:
            plan = await client.plan(
                q,
                output_dir=output_dir,
                layout=layout,
                max_total_gb=max_total_gb,
            )
        result = plan.model_dump(mode="json")
        if freeze_plan:
            result["plan_id"] = await asyncio.to_thread(operations.freeze, plan)
        return result


@mcp.tool()
async def run_approved_plan(plan_id: str) -> dict:
    """Start an approved frozen plan without searching again. Returns job_id at top level."""
    with _tool_errors():
        job = await asyncio.to_thread(operations.run_saved, plan_id)
        return job.model_dump(mode="json")


@mcp.tool()
async def control_download_job(
    job_id: str,
    plan_sha256: str,
    action: Literal["pause", "resume", "retry", "low", "normal", "high"],
) -> dict:
    """Use job.authorization.plan_sha256 from get_download_status, not plan_id.

    Pause/resume control a live worker. Retry creates a new job. Return the job record.
    """
    with _tool_errors():
        job = await asyncio.to_thread(control, job_id, action, digest=plan_sha256)
        return job.model_dump(mode="json")


@mcp.tool()
async def check_environment(
    path: str = ".", plan_id: str | None = None, offline: bool = False
) -> dict:
    """Check storage and optional catalogue and replica connectivity."""
    with _tool_errors():
        return await doctor(Path(path), plan_id, offline)


@mcp.tool()
async def acquisition_report(path: str, plan_id: str | None = None) -> dict:
    """Verify the manifest and collect provenance and scientific audit results."""
    with _tool_errors():
        return await asyncio.to_thread(report, Path(path), plan_id)


@mcp.tool()
async def download_datasets(
    output_dir: str = "./cmip_data",
    project: Project = "cmip7",
    source_id: list[str] | str | None = None,
    experiment_id: list[str] | str | None = None,
    variable_id: list[str] | str | None = None,
    frequency: list[str] | str | None = None,
    realm: list[str] | str | None = None,
    branding_suffix: list[str] | str | None = None,
    region: list[str] | str | None = None,
    table_id: list[str] | str | None = None,
    variant_label: list[str] | str | None = None,
    grid_label: list[str] | str | None = None,
    activity_id: list[str] | str | None = None,
    institution_id: list[str] | str | None = None,
    years: str | None = None,
    one_member: bool = False,
    probe_missing: bool = False,
    require_complete: bool = False,
    with_cell_measures: bool = False,
    solr_search: bool = False,
    limit: int = 50,
    layout: Layout = "compact",
    max_total_gb: float = 10.0,
    confirm_large: bool = False,
    concurrency: int = 4,
    segmented: bool = False,
    segment_count: int = 4,
    verify_checksum: bool = True,
    solr_fallback: bool = True,
    validate_netcdf: bool = False,
    mirrors: list[str] | str | None = None,
    local_roots: list[str] | str | None = None,
    proxy: str | None = None,
    node: NodeName = "auto",
    ctx: Context | None = None,
    requirements: str | None = None,
) -> dict[str, Any]:
    """Search again and transfer in the foreground. Use run_approved_plan for frozen IDs."""
    with _tool_errors():
        q = _make_query(
            project=project,
            source_id=source_id,
            experiment_id=experiment_id,
            variable_id=variable_id,
            frequency=frequency,
            realm=realm,
            branding_suffix=branding_suffix,
            region=region,
            table_id=table_id,
            variant_label=variant_label,
            grid_label=grid_label,
            activity_id=activity_id,
            institution_id=institution_id,
            years=years,
            one_member=one_member,
            probe_missing=probe_missing,
            require_complete=require_complete,
            with_cell_measures=with_cell_measures,
            solr_search=solr_search,
            limit=limit,
        )
        if requirements:
            q.requirements = read_requirements(requirements)
        async with CMIPClient(
            node=node,
            proxy=proxy,
            mirrors=_normalize_str_list(mirrors),
            local_roots=_normalize_str_list(local_roots, split_pathsep=True),
        ) as client:
            cfg, plan, guard = await _plan_and_guard(
                client,
                q,
                output_dir=output_dir,
                layout=layout,
                max_total_gb=max_total_gb,
                confirm_large=confirm_large,
                concurrency=concurrency,
                segmented=segmented,
                segment_count=segment_count,
                verify_checksum=verify_checksum,
                solr_fallback=solr_fallback,
                proxy=proxy,
                node=node,
            )
            if guard is not None:
                return guard

            async def _on_prog(
                _done_f: int,
                _tot_f: int,
                done_b: int,
                tot_b: int,
                _cur: str | None,
            ) -> None:
                if ctx is not None:
                    await ctx.report_progress(progress=done_b, total=max(tot_b, 1))

            cfg.validate_netcdf = validate_netcdf
            report = await client.download(plan, cfg, on_progress=_on_prog)
        dl_status = (
            "completed"
            if report.failed == 0
            else (
                "failed"
                if report.downloaded == 0 and report.skipped == 0
                else "completed_with_errors"
            )
        )
        return {
            "status": dl_status,
            "notices": plan.notices,
            "report": report.model_dump(mode="json"),
        }


@mcp.tool()
async def start_download_job(
    output_dir: str = "./cmip_data",
    project: Project = "cmip7",
    source_id: list[str] | str | None = None,
    experiment_id: list[str] | str | None = None,
    variable_id: list[str] | str | None = None,
    frequency: list[str] | str | None = None,
    realm: list[str] | str | None = None,
    branding_suffix: list[str] | str | None = None,
    region: list[str] | str | None = None,
    table_id: list[str] | str | None = None,
    variant_label: list[str] | str | None = None,
    grid_label: list[str] | str | None = None,
    activity_id: list[str] | str | None = None,
    institution_id: list[str] | str | None = None,
    years: str | None = None,
    one_member: bool = False,
    probe_missing: bool = False,
    require_complete: bool = False,
    with_cell_measures: bool = False,
    solr_search: bool = False,
    limit: int = 50,
    layout: Layout = "compact",
    max_total_gb: float = 10.0,
    confirm_large: bool = False,
    concurrency: int = 4,
    segmented: bool = True,
    segment_count: int = 4,
    verify_checksum: bool = True,
    solr_fallback: bool = True,
    validate_netcdf: bool = False,
    mirrors: list[str] | str | None = None,
    local_roots: list[str] | str | None = None,
    proxy: str | None = None,
    node: NodeName = "auto",
    requirements: str | None = None,
) -> dict[str, Any]:
    """Search again and start a background transfer. On success track job.job_id."""
    with _tool_errors():
        q = _make_query(
            project=project,
            source_id=source_id,
            experiment_id=experiment_id,
            variable_id=variable_id,
            frequency=frequency,
            realm=realm,
            branding_suffix=branding_suffix,
            region=region,
            table_id=table_id,
            variant_label=variant_label,
            grid_label=grid_label,
            activity_id=activity_id,
            institution_id=institution_id,
            years=years,
            one_member=one_member,
            probe_missing=probe_missing,
            require_complete=require_complete,
            with_cell_measures=with_cell_measures,
            solr_search=solr_search,
            limit=limit,
        )
        if requirements:
            q.requirements = read_requirements(requirements)
        async with CMIPClient(
            node=node,
            proxy=proxy,
            mirrors=_normalize_str_list(mirrors),
            local_roots=_normalize_str_list(local_roots, split_pathsep=True),
        ) as client:
            cfg, plan, guard = await _plan_and_guard(
                client,
                q,
                output_dir=output_dir,
                layout=layout,
                max_total_gb=max_total_gb,
                confirm_large=confirm_large,
                concurrency=concurrency,
                segmented=segmented,
                segment_count=segment_count,
                verify_checksum=verify_checksum,
                solr_fallback=solr_fallback,
                proxy=proxy,
                node=node,
            )
            if guard is not None:
                return guard
            cfg.validate_netcdf = validate_netcdf
            cfg.recovery_rounds = 5
            job = await asyncio.to_thread(client.start_job, plan, cfg)
        return {
            "status": "started",
            "job": job.model_dump(mode="json"),
            "plan": plan.model_dump(mode="json"),
        }


@mcp.tool()
async def get_download_status(job_id: str | None = None) -> dict[str, Any]:
    """Get status of one background download job or list all jobs if job_id is omitted."""
    with _tool_errors():
        client = CMIPClient()
        if job_id:
            job = await asyncio.to_thread(client.get_job, job_id)
            report = await asyncio.to_thread(client.read_job_report, job_id)
            return {
                "job": job.model_dump(mode="json"),
                "report": report,
            }
        jobs = await asyncio.to_thread(client.list_jobs)
        return {"jobs": [j.model_dump(mode="json") for j in jobs]}


@mcp.tool()
async def cancel_download_job(job_id: str, plan_sha256: str | None = None) -> dict[str, Any]:
    """Review current authorization, then pass its plan_sha256 to cancel the intended job."""
    with _tool_errors():
        client = CMIPClient()
        current = await asyncio.to_thread(client.get_job, job_id)
        digest = current.authorization.get("plan_sha256")
        if digest and plan_sha256 != digest:
            return {"status": "review_authorization", "job": current.model_dump(mode="json")}
        job = await asyncio.to_thread(client.cancel_job, job_id)
        return {"job": job.model_dump(mode="json")}


@mcp.tool()
async def verify_local_files(
    path: str,
    local_roots: list[str] | str | None = None,
    validate_netcdf: bool = False,
    plans: list[str] | None = None,
    additional_paths: list[str] | None = None,
    scientific: bool = False,
) -> dict[str, Any]:
    """Check local sizes and SHA-256 against manifest.json, optionally validate NetCDF.

    For reconciliation pass plans as JSON file paths, additional_paths for other
    manifests and scientific=True for a combined audit. Do not pass plan IDs.
    """
    with _tool_errors():
        if plans:
            if validate_netcdf or local_roots:
                raise ValueError("Use scientific and manifest paths for reconciliation")
            return await asyncio.to_thread(
                reconcile, [path, *(additional_paths or [])], plans, scientific
            )
        if additional_paths or scientific:
            raise ValueError("Reconciliation requires plans")
        client = CMIPClient(local_roots=_normalize_str_list(local_roots, split_pathsep=True))
        report = await asyncio.to_thread(client.verify, path, validate_netcdf=validate_netcdf)
        return report.model_dump(mode="json")


@mcp.tool()
async def diagnose_download(path: str) -> dict[str, Any]:
    """Inspect file states, retry times and throughput without downloading."""
    with _tool_errors():
        return await asyncio.to_thread(diagnose, path)


@mcp.tool()
async def repair_download(
    path: str, dry_run: bool = True, confirm_large: bool = False, validate_netcdf: bool = False
) -> dict[str, Any]:
    """Reconcile the saved queue. Inspect dry run before starting background repair."""
    with _tool_errors():
        plan = await asyncio.to_thread(
            repair_plan, path, None if confirm_large else 10, defer_checks=True
        )
        if dry_run or not plan.disk_ok or plan.exceeds_limit:
            status = (
                "dry_run"
                if dry_run
                else ("insufficient_disk_space" if not plan.disk_ok else "confirmation_required")
            )
            return dict(status=status, plan=plan.model_dump(mode="json"))
        cfg = DownloadConfig(
            segmented=True,
            recovery_rounds=5,
            validate_netcdf=validate_netcdf,
        )
        job = await asyncio.to_thread(CMIPClient().start_job, plan, cfg)
        return dict(status="started", job=job.model_dump(mode="json"))


@mcp.tool()
async def audit_scientific_data(path: str) -> dict[str, Any]:
    """Inspect local CF coordinates, calendar, coverage and gaps without downloading."""
    with _tool_errors():
        return await asyncio.to_thread(scientific_audit, path)


@mcp.tool()
async def audit_local_files(
    path: str,
    proxy: str | None = None,
    node: NodeName = "auto",
) -> dict[str, Any]:
    """Audit manifest.json against STAC with CMIP6 Solr version fallback."""
    with _tool_errors():
        async with CMIPClient(node=node, proxy=proxy) as client:
            report = await client.audit(path)
        return report.model_dump(mode="json")


@mcp.tool()
async def export_download_list(
    output_dir: str = "./cmip_data",
    fmt: ExportFormat = "urls",
    output_file: str | None = None,
    project: Project = "cmip7",
    source_id: list[str] | str | None = None,
    experiment_id: list[str] | str | None = None,
    variable_id: list[str] | str | None = None,
    frequency: list[str] | str | None = None,
    realm: list[str] | str | None = None,
    branding_suffix: list[str] | str | None = None,
    region: list[str] | str | None = None,
    table_id: list[str] | str | None = None,
    variant_label: list[str] | str | None = None,
    grid_label: list[str] | str | None = None,
    activity_id: list[str] | str | None = None,
    institution_id: list[str] | str | None = None,
    years: str | None = None,
    one_member: bool = False,
    probe_missing: bool = False,
    require_complete: bool = False,
    with_cell_measures: bool = False,
    limit: int = 50,
    layout: Layout = "compact",
    mirrors: list[str] | str | None = None,
    local_roots: list[str] | str | None = None,
    proxy: str | None = None,
    node: NodeName = "auto",
    requirements: str | None = None,
    batch_size: int | None = None,
) -> dict[str, Any]:
    """Export CSV, IDM text batches, URLs, aria2c, wget, Globus, OPeNDAP or Kerchunk."""
    with _tool_errors():
        q = _make_query(
            project=project,
            source_id=source_id,
            experiment_id=experiment_id,
            variable_id=variable_id,
            frequency=frequency,
            realm=realm,
            branding_suffix=branding_suffix,
            region=region,
            table_id=table_id,
            variant_label=variant_label,
            grid_label=grid_label,
            activity_id=activity_id,
            institution_id=institution_id,
            years=years,
            one_member=one_member,
            probe_missing=probe_missing,
            require_complete=require_complete,
            with_cell_measures=with_cell_measures,
            limit=limit,
        )
        if requirements:
            q.requirements = read_requirements(requirements)
        async with CMIPClient(
            node=node,
            proxy=proxy,
            mirrors=_normalize_str_list(mirrors),
            local_roots=_normalize_str_list(local_roots, split_pathsep=True),
        ) as client:
            plan = await client.plan(q, output_dir=output_dir, layout=layout)
            content = await asyncio.to_thread(
                client.export, plan, fmt=fmt, output_path=output_file, batch_size=batch_size
            )
        exported_count = (
            len(content.splitlines())
            if not batch_size and fmt in ("urls", "opendap", "kerchunk", "globus")
            else plan.files_to_download
        )
        return {
            "format": fmt,
            "output_file": output_file,
            "batch_files": content.splitlines()
            if (batch_size or fmt == "idm" and output_file)
            else [],
            "file_count": exported_count,
            "content": content,
        }


@mcp.tool()
async def search_cloud_mirrors(
    provider: CloudProvider = "all",
    project: Project = "cmip6",
    source_id: list[str] | str | None = None,
    experiment_id: list[str] | str | None = None,
    variable_id: list[str] | str | None = None,
    table_id: list[str] | str | None = None,
    variant_label: list[str] | str | None = None,
    grid_label: list[str] | str | None = None,
    activity_id: list[str] | str | None = None,
    institution_id: list[str] | str | None = None,
    one_member: bool = False,
    limit: int = 50,
    refresh: bool = False,
    proxy: str | None = None,
) -> dict[str, Any]:
    """Search third-party Pangeo GCS & AWS CMIP6 cloud Zarr mirrors (cached locally)."""
    with _tool_errors():
        q = _make_query(
            project=project,
            source_id=source_id,
            experiment_id=experiment_id,
            variable_id=variable_id,
            table_id=table_id,
            variant_label=variant_label,
            grid_label=grid_label,
            activity_id=activity_id,
            institution_id=institution_id,
            one_member=one_member,
            limit=limit,
        )
        async with CMIPClient(proxy=proxy) as client:
            res = await client.search_cloud(q, provider=provider, refresh=refresh)
        return res.model_dump(mode="json")


@mcp.prompt()
def download_cmip_data(request: str, output_dir: str = "./cmip_data") -> str:
    """Guide an AI agent through safe CMIP7/CMIP6 natural-language discovery and download."""
    return f"{_WORKFLOW}\n\nUser request: {request}\nTarget directory: {output_dir}"


def run_mcp_server() -> None:
    """Run cmipget MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    run_mcp_server()
