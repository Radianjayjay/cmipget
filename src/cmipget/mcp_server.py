from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

try:
    from mcp.server import MCPServer
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x fallback
    from mcp.server.fastmcp import Context  # type: ignore[no-redef]
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[assignment]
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

mcp = MCPServer("cmipget")


@contextmanager
def _tool_errors() -> Iterator[None]:
    """Surface actionable domain/input errors to MCP clients instead of generic crashes."""
    try:
        yield
    except ToolError:
        raise
    except (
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
    limit: int = 50,
) -> Query:
    return Query(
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
        limit=limit,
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
        gb = plan.bytes_to_download / (1024**3)
        return (
            cfg,
            plan,
            {
                "status": "confirmation_required",
                "reason": (
                    f"Planned download is {gb:.2f} GB, exceeding max_total_gb={max_total_gb}. "
                    "Confirm with the user, then retry with confirm_large=True or a higher "
                    "max_total_gb, or use start_download_job."
                ),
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
    limit: int = 50,
    layout: Layout = "compact",
    max_total_gb: float = 10.0,
    mirrors: list[str] | str | None = None,
    local_roots: list[str] | str | None = None,
    proxy: str | None = None,
    node: NodeName = "auto",
) -> dict[str, Any]:
    """Build a download plan showing file counts, sizes, disk check, and warnings."""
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
        return plan.model_dump(mode="json")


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
    limit: int = 50,
    layout: Layout = "compact",
    max_total_gb: float = 10.0,
    confirm_large: bool = False,
    concurrency: int = 4,
    segmented: bool = False,
    segment_count: int = 4,
    verify_checksum: bool = True,
    solr_fallback: bool = True,
    mirrors: list[str] | str | None = None,
    local_roots: list[str] | str | None = None,
    proxy: str | None = None,
    node: NodeName = "auto",
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Plan and download CMIP7/CMIP6 datasets with resume and SHA-256 verification."""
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
    limit: int = 50,
    layout: Layout = "compact",
    max_total_gb: float = 10.0,
    confirm_large: bool = False,
    concurrency: int = 4,
    segmented: bool = False,
    segment_count: int = 4,
    verify_checksum: bool = True,
    solr_fallback: bool = True,
    mirrors: list[str] | str | None = None,
    local_roots: list[str] | str | None = None,
    proxy: str | None = None,
    node: NodeName = "auto",
) -> dict[str, Any]:
    """Start a non-blocking background download job for large multi-GB CMIP batches."""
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
async def cancel_download_job(job_id: str) -> dict[str, Any]:
    """Cancel a running background download job (partial .part files remain resumable)."""
    with _tool_errors():
        job = await asyncio.to_thread(CMIPClient().cancel_job, job_id)
        return {"job": job.model_dump(mode="json")}


@mcp.tool()
async def verify_local_files(
    path: str,
    local_roots: list[str] | str | None = None,
) -> dict[str, Any]:
    """Verify downloaded files against manifest.json (file size and SHA-256 checksum)."""
    with _tool_errors():
        client = CMIPClient(local_roots=_normalize_str_list(local_roots, split_pathsep=True))
        report = await asyncio.to_thread(client.verify, path)
        return report.model_dump(mode="json")


@mcp.tool()
async def audit_local_files(
    path: str,
    proxy: str | None = None,
    node: NodeName = "auto",
) -> dict[str, Any]:
    """Audit manifest.json against live ESGF-NG STAC for retractions or newer versions."""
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
) -> dict[str, Any]:
    """Export matching download plan as urls, aria2c, wget, Globus, OPeNDAP, or Kerchunk."""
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
        async with CMIPClient(
            node=node,
            proxy=proxy,
            mirrors=_normalize_str_list(mirrors),
            local_roots=_normalize_str_list(local_roots, split_pathsep=True),
        ) as client:
            plan = await client.plan(q, output_dir=output_dir, layout=layout)
            content = await asyncio.to_thread(
                client.export, plan, fmt=fmt, output_path=output_file
            )
        exported_count = (
            len(content.splitlines())
            if fmt in ("urls", "opendap", "kerchunk", "globus")
            else plan.files_to_download
        )
        return {
            "format": fmt,
            "output_file": output_file,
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
    return (
        f"User request: {request}\nTarget directory: {output_dir}\n\n"
        "Follow these steps strictly:\n"
        "1. Call resolve_terms to translate Chinese/English climate terms into CMIP7/CMIP6 IDs.\n"
        "2. Call list_facets / search_datasets to verify ESGF-NG availability (pass "
        "require_complete=True when comparing multiple models/experiments, or "
        "with_cell_measures=True if area weights are needed). Alternatively, call "
        "search_cloud_mirrors to inspect third-party CMIP6 Pangeo GCS/AWS Zarr URIs "
        "(note: Zarr export is via CLI `cmipget cloud download`, not MCP `download_datasets`).\n"
        "3. Call plan_download first; inspect bytes_to_download, warnings, notices (such as "
        "unverified probed files), and hints. If multiple variants exist, ask or use "
        "one_member=True. Confirm large transfers with the user.\n"
        "4. Download via download_datasets (use segmented=True for large files) or "
        "start_download_job for multi-GB transfers.\n"
        "5. Run verify_local_files (and optionally audit_local_files) on the output directory "
        "and report exact paths, SHA-256 verification, and file provenance source."
    )


def run_mcp_server() -> None:
    """Run cmipget MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    run_mcp_server()
