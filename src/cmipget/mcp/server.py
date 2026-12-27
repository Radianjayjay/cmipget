from __future__ import annotations

import functools
import inspect
import json
import math
import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, get_type_hints

import httpx

from cmipget import models as m
from cmipget.client import CMIPClient
from cmipget.discovery.requirements import read_requirements
from cmipget.planning.approval import transfer_blocker

try:
    from mcp.server import MCPServer
    from mcp.server.mcpserver import Context as Context
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x fallback
    from mcp.server.fastmcp import Context as Context  # type: ignore[attr-defined,no-redef]
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[attr-defined,no-redef]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef]

_WORKFLOW = """Respond in the user's language. Work on the MCP server's filesystem.
For status, call get_download_status. For existing files, use verify_local_files,
audit_scientific_data (local), audit_local_files (online), or adopt_local_files
(existing directories). For large directories (>100 files), pass summary_only=True,
issues_only=True, or max_items to stay within context budgets. For paper citations
and reproducible bundles, use generate_citations (with lock_output) and
reproduce_lockfile. For stalled jobs or slow/failing mirrors, run check_environment
(layered search/catalog/file checks), read authorization and handoff, then
diagnose_download. Respect active HTTP 429/503 cooldowns (retry_at); do not kill
or duplicate running jobs during backoff. Preview repair_download and prune_jobs
with dry_run=True. Never run two writers in one directory.
For new data, use resolve_terms, list_facets and search_datasets as needed; use
manage_catalog for offline cache queries, WCRP CV sync, and notify-only release alerts.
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
StrList = list[str] | str | None
_TOOL_ERRORS = (
    sqlite3.Error, ValueError, FileNotFoundError, RuntimeError,
    json.JSONDecodeError, OSError, httpx.HTTPError, ImportError,
)
_Q_LISTS = tuple(
    "source_id experiment_id variable_id frequency realm branding_suffix "
    "region table_id variant_label grid_label activity_id institution_id".split()
)
_Q_SCALARS = tuple(
    "project years one_member probe_missing require_complete "
    "with_cell_measures solr_search limit".split()
)
_SPECS: dict[str, tuple[Any, Any]] = {
    **{k: (StrList, None) for k in (*_Q_LISTS, "mirrors", "local_roots")},
    **{
        k: (bool, False)
        for k in (
            "one_member probe_missing require_complete with_cell_measures "
            "solr_search confirm_large segmented validate_netcdf refresh"
        ).split()
    },
    "output_dir": (str, "./cmip_data"), "project": (m.Project, "cmip7"),
    "years": (str | None, None), "limit": (int, 50), "layout": (m.Layout, "compact"),
    "max_total_gb": (float, 10.0), "concurrency": (int, 4), "segment_count": (int, 4),
    "verify_checksum": (bool, True), "solr_fallback": (bool, True),
    "proxy": (str | None, None), "node": (m.NodeName, "auto"),
    "requirements": (str | None, None), "provider": (m.CloudProvider, "all"),
}
_CFG_KEYS = "node concurrency proxy segmented segment_count verify_checksum solr_fallback".split()
Q_FACETS = tuple("source_id experiment_id variable_id frequency realm table_id".split())
Q_FULL = ("project", *_Q_LISTS, *_Q_SCALARS[1:])
Q_PLAN = ("output_dir", *Q_FULL, *"layout mirrors local_roots proxy node requirements".split())
Q_CLOUD = tuple(
    "source_id experiment_id variable_id table_id variant_label "
    "grid_label activity_id institution_id one_member limit refresh proxy".split()
)
DL_OPTS = tuple(
    "layout max_total_gb confirm_large concurrency segmented segment_count "
    "verify_checksum solr_fallback validate_netcdf mirrors local_roots "
    "proxy node requirements".split()
)

def dump(obj: Any) -> Any:
    return obj.model_dump(mode="json")

def tool(
    *, params: Sequence[str] = (), overrides: dict[str, tuple[Any, Any]] | None = None
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        sig, res = inspect.signature(fn), get_type_hints(fn, include_extras=True)
        merged, kind = {**_SPECS, **(overrides or {})}, inspect.Parameter.POSITIONAL_OR_KEYWORD
        base = [
            p.replace(annotation=res.get(p.name, p.annotation))
            for p in sig.parameters.values() if p.kind != inspect.Parameter.VAR_KEYWORD
        ]
        extra = [
            inspect.Parameter(k, kind, default=merged[k][1], annotation=merged[k][0])
            for k in params
        ]
        new_sig = sig.replace(parameters=[*base, *extra])

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            b = new_sig.bind(*args, **kwargs)
            b.apply_defaults()
            return await fn(**b.arguments)

        wrapper.__signature__ = new_sig  # type: ignore[attr-defined]
        wrapper.__annotations__ = {**res, **{k: merged[k][0] for k in params}}
        return mcp.tool()(wrapper)

    return decorator

@contextmanager
def tool_errors() -> Iterator[None]:
    """Surface actionable domain/input errors to MCP clients instead of generic crashes."""
    try:
        yield
    except ToolError:
        raise
    except _TOOL_ERRORS as exc:
        raise ToolError(str(exc)) from exc

def _normalize_str_list(items: StrList, *, split_pathsep: bool = False) -> list[str] | None:
    if items is None:
        return None
    if isinstance(items, str):
        parts = items.split(os.pathsep) if split_pathsep else [items]
        parsed = [s.strip() for chunk in parts for s in chunk.split(",")]
        if all(p == "" for p in parsed):
            raise ValueError("Empty specification string.")
        return [p for p in parsed if p]
    return [str(s).strip() for s in items if str(s).strip()] or None

def check_allowed_path(path: str | Path) -> Path:
    resolved = Path(path).expanduser().resolve()
    raw = os.environ.get("CMIPGET_ALLOWED_ROOTS", "").strip()
    if not raw:
        return resolved
    roots = [
        Path(part.strip()).expanduser().resolve()
        for part in raw.split(os.pathsep)
        if part.strip()
    ]
    if not roots:
        raise ValueError("CMIPGET_ALLOWED_ROOTS is set but contains no usable roots")
    if not any(resolved.is_relative_to(r) for r in roots):
        raise ValueError(f"Path outside CMIPGET_ALLOWED_ROOTS: {resolved}")
    return resolved


def check_allowed_roots(items: StrList) -> list[str] | None:
    raw = _normalize_str_list(items, split_pathsep=True)
    if not raw:
        return None
    return [str(check_allowed_path(r)) for r in raw]


def make_query(params: dict[str, Any] | None = None, **kw: Any) -> m.Query:
    src = params if params is not None else kw
    data = {
        **{k: src.get(k) or [] for k in _Q_LISTS},
        **{k: src[k] for k in _Q_SCALARS if k in src},
    }
    q = m.Query.model_validate(data)
    if req := src.get("requirements"):
        q.requirements = read_requirements(check_allowed_path(req))
    return q

def client_from(params: dict[str, Any]) -> CMIPClient:
    return CMIPClient(
        node=params.get("node", "auto"), proxy=params.get("proxy"),
        mirrors=_normalize_str_list(params.get("mirrors")),
        local_roots=check_allowed_roots(params.get("local_roots")),
    )

async def plan_and_guard(
    client: CMIPClient, q: m.Query, params: dict[str, Any]
) -> tuple[m.DownloadConfig, m.DownloadPlan, dict[str, Any] | None]:
    max_gb = params["max_total_gb"]
    if not math.isfinite(max_gb) or max_gb < 0:
        raise ValueError(f"max_total_gb must be finite and >= 0, got {max_gb}")
    out_dir = str(check_allowed_path(params["output_dir"]))
    cfg = m.DownloadConfig(
        **{k: params[k] for k in _CFG_KEYS}, validate_netcdf=params.get("validate_netcdf", False)
    )
    plan = await client.plan(
        q, output_dir=out_dir, layout=params["layout"],
        max_total_gb=None if params["confirm_large"] else max_gb,
        verify_existing=params["verify_checksum"],
    )
    try:
        blocker = transfer_blocker(plan)
    except ValueError:
        blocker = "incomplete_requirements"
    if blocker:
        res: dict[str, Any] = {"status": blocker, "plan": dump(plan)}
        if blocker == "confirmation_required":
            suffix = " Confirm before setting confirm_large=True."
            res["reason"] = plan.confirmation_reason() + suffix
        return cfg, plan, res
    return cfg, plan, None

@mcp.prompt()
def download_cmip_data(request: str, output_dir: str = "./cmip_data") -> str:
    """Guide an AI agent through safe CMIP7/CMIP6 natural-language discovery and download."""
    return f"{_WORKFLOW}\n\nUser request: {request}\nTarget directory: {output_dir}"

def run_mcp_server() -> None:
    """Run cmipget MCP server over stdio."""
    mcp.run()
