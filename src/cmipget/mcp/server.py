from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from cmipget.planning.approval import transfer_blocker

try:
    from mcp.server import MCPServer
    from mcp.server.mcpserver import Context as Context
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x fallback
    from mcp.server.fastmcp import Context as Context  # type: ignore[attr-defined,no-redef]
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[attr-defined,no-redef]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef]

from cmipget.client import CMIPClient
from cmipget.models import (
    DownloadConfig,
    DownloadPlan,
    Layout,
    NodeName,
    Project,
    Query,
)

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
        blocker = transfer_blocker(plan)
    except ValueError:
        return (
            cfg,
            plan,
            {"status": "incomplete_requirements", "plan": plan.model_dump(mode="json")},
        )
    if blocker == "insufficient_disk_space":
        return (
            cfg,
            plan,
            {
                "status": "insufficient_disk_space",
                "plan": plan.model_dump(mode="json"),
            },
        )
    if blocker == "confirmation_required":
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


@mcp.prompt()
def download_cmip_data(request: str, output_dir: str = "./cmip_data") -> str:
    """Guide an AI agent through safe CMIP7/CMIP6 natural-language discovery and download."""
    return f"{_WORKFLOW}\n\nUser request: {request}\nTarget directory: {output_dir}"


def run_mcp_server() -> None:
    """Run cmipget MCP server over stdio."""
    mcp.run()
