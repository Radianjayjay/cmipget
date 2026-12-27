from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from cmipget import models as m
from cmipget import operations
from cmipget.client import CMIPClient
from cmipget.discovery.catalog import (
    SubscriptionStore,
    diff_snapshots,
    load_cv,
    query_offline_cache,
    sync_cv,
)
from cmipget.jobs.manager import control
from cmipget.jobs.manager import prune_jobs as prune_jobs_store
from cmipget.jobs.recovery import diagnose, repair_plan
from cmipget.mcp import server as s
from cmipget.mcp.server import Context, StrList, mcp
from cmipget.output.citation import (
    CiteFormat,
    build_citations,
    export_lockfile,
    render_citations,
)
from cmipget.output.report import report
from cmipget.planning.approval import transfer_blocker
from cmipget.validation.diagnostics import doctor
from cmipget.validation.reconcile import reconcile
from cmipget.validation.science import scientific_audit

_run = asyncio.to_thread


def _trim_items(
    data: dict[str, Any],
    key: str,
    *,
    summary_only: bool = False,
    issues_only: bool = False,
    max_items: int | None = None,
    issue_pred: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    if not (summary_only or issues_only or max_items is not None):
        return data
    if max_items is not None and max_items < 0:
        raise ValueError("max_items must be >= 0")
    items = data.get(key)
    if not isinstance(items, list):
        return data
    out = dict(data)
    total = len(items)
    if summary_only:
        out[key] = []
        out[f"{key}_total"] = total
        out[f"{key}_omitted"] = total
        return out
    filtered = [x for x in items if issue_pred(x)] if (issues_only and issue_pred) else items
    if max_items is not None and len(filtered) > max_items:
        out[key] = filtered[:max_items]
        out[f"{key}_total"] = total
        out[f"{key}_omitted"] = total - max_items
    else:
        out[key] = filtered
        if len(filtered) != total:
            out[f"{key}_total"] = total
            out[f"{key}_omitted"] = total - len(filtered)
    return out


@s.tool(params=(*s.Q_FACETS, "proxy", "node"))
async def list_facets(
    project: m.SingleProject = "cmip7", fields: StrList = None, **kw: Any
) -> dict[str, Any]:
    """List available CMIP7/CMIP6 models, experiments, variables, or frequencies."""
    p = {**kw, "project": project}
    with s.tool_errors():
        f_list = s._normalize_str_list(fields)
        async with s.client_from(p) as cl:
            return s.dump(await cl.facets(project=project, fields=f_list, query=s.make_query(p)))

@mcp.tool()
async def resolve_terms(
    terms: StrList, project: m.SingleProject = "cmip7",
    proxy: str | None = None, node: m.NodeName = "auto",
) -> dict[str, Any]:
    """Resolve Chinese/English climate phrases or typos to CMIP7/CMIP6 facet IDs."""
    with s.tool_errors():
        t_list = s._normalize_str_list(terms) or []
        async with CMIPClient(node=node, proxy=proxy) as cl:
            res = await cl.resolve_terms(t_list, project=project)
        return {"project": project, "resolved": [s.dump(r) for r in res]}

@s.tool(params=(*s.Q_FULL, "proxy", "node"))
async def search_datasets(**kw: Any) -> dict[str, Any]:
    """Search ESGF-NG STAC for CMIP7/CMIP6 datasets with ambiguity & cross-gen hints."""
    with s.tool_errors():
        async with s.client_from(kw) as cl:
            return s.dump(await cl.search(s.make_query(kw)))

@s.tool(params=(*s.Q_PLAN, "max_total_gb"))
async def plan_download(freeze_plan: bool = False, **kw: Any) -> dict[str, Any]:
    """Estimate files, bytes, disk and ambiguity without downloading data.

    Pass requirements as a server-side CSV path. freeze_plan=True saves the exact
    selection and adds plan_id to the flat result. Approval is a separate CLI step.
    """
    with s.tool_errors():
        out_dir = str(s.check_allowed_path(kw["output_dir"]))
        async with s.client_from(kw) as cl:
            p = await cl.plan(
                s.make_query(kw), output_dir=out_dir,
                layout=kw["layout"], max_total_gb=kw["max_total_gb"],
            )
        res = s.dump(p)
        if freeze_plan:
            res["plan_id"] = await _run(operations.freeze, p)
        return res

@mcp.tool()
async def run_approved_plan(plan_id: str) -> dict:
    """Start an approved frozen plan without searching again. Returns job_id at top level."""
    with s.tool_errors():
        try:
            return s.dump(await _run(operations.run_saved, plan_id))
        except operations.ApprovalRequired:
            return {
                "status": "approval_required", "plan_id": plan_id,
                "reason": "Review the saved plan and approve it on the same host.",
            }

@mcp.tool()
async def control_download_job(
    job_id: str, plan_sha256: str,
    action: Literal["pause", "resume", "retry", "low", "normal", "high"],
) -> dict:
    """Use job.authorization.plan_sha256 from get_download_status, not plan_id.

    Pause/resume control a live worker. Retry creates a new job. Return the job record.
    """
    with s.tool_errors():
        return s.dump(await _run(control, job_id, action, digest=plan_sha256))

@mcp.tool()
async def check_environment(
    path: str = ".",
    plan_id: str | None = None,
    offline: bool = False,
    proxy: str | None = None,
) -> dict:
    """Run layered diagnostics across storage, search (STAC/Solr), catalog XML, and file Range."""
    with s.tool_errors():
        target = s.check_allowed_path(path)
        return await doctor(target, plan_id, offline, proxy=proxy)

@mcp.tool()
async def acquisition_report(
    path: str,
    plan_id: str | None = None,
    summary_only: bool = False,
    issues_only: bool = False,
    max_items: int | None = None,
) -> dict:
    """Verify the manifest and collect provenance and scientific audit results."""
    with s.tool_errors():
        data = await _run(report, s.check_allowed_path(path), plan_id)
        return _trim_items(
            data,
            "records",
            summary_only=summary_only,
            issues_only=issues_only,
            max_items=max_items,
            issue_pred=lambda r: bool(r.get("issues")) or r.get("check") != "ok",
        )

@s.tool(params=("output_dir", *s.Q_FULL, *s.DL_OPTS))
async def download_datasets(ctx: Context | None = None, **kw: Any) -> dict[str, Any]:
    """Search again and transfer in the foreground. Use run_approved_plan for frozen IDs."""
    with s.tool_errors():
        async with s.client_from(kw) as cl:
            cfg, p, guard = await s.plan_and_guard(cl, s.make_query(kw), kw)
            if guard is not None:
                return guard

            async def _on_prog(_df: int, _tf: int, db: int, tb: int, _c: str | None) -> None:
                if ctx is not None:
                    await ctx.report_progress(progress=db, total=max(tb, 1))

            rep = await cl.download(p, cfg, on_progress=_on_prog)
        st = (
            "completed" if rep.failed == 0
            else ("failed" if rep.downloaded == 0 and rep.skipped == 0 else "completed_with_errors")
        )
        return {"status": st, "notices": p.notices, "report": s.dump(rep)}

@s.tool(params=("output_dir", *s.Q_FULL, *s.DL_OPTS), overrides={"segmented": (bool, True)})
async def start_download_job(**kw: Any) -> dict[str, Any]:
    """Search again and start a background transfer. On success track job.job_id."""
    with s.tool_errors():
        async with s.client_from(kw) as cl:
            cfg, p, guard = await s.plan_and_guard(cl, s.make_query(kw), kw)
            if guard is not None:
                return guard
            cfg.recovery_rounds = 5
            job = await _run(cl.start_job, p, cfg)
        return {"status": "started", "job": s.dump(job), "plan": s.dump(p)}

@mcp.tool()
async def get_download_status(job_id: str | None = None) -> dict[str, Any]:
    """Get status of one background download job or list all jobs if job_id is omitted."""
    with s.tool_errors():
        cl = CMIPClient()
        if job_id:
            return {
                "job": s.dump(await _run(cl.get_job, job_id)),
                "report": await _run(cl.read_job_report, job_id),
            }
        return {"jobs": [s.dump(j) for j in await _run(cl.list_jobs)]}

@mcp.tool()
async def cancel_download_job(job_id: str, plan_sha256: str | None = None) -> dict[str, Any]:
    """Review current authorization, then pass its plan_sha256 to cancel the intended job."""
    with s.tool_errors():
        cl = CMIPClient()
        cur = await _run(cl.get_job, job_id)
        if (digest := cur.authorization.get("plan_sha256")) and plan_sha256 != digest:
            return {"status": "review_authorization", "job": s.dump(cur)}
        return {"job": s.dump(await _run(cl.cancel_job, job_id))}

@mcp.tool()
async def verify_local_files(
    path: str,
    local_roots: StrList = None,
    validate_netcdf: bool = False,
    plans: StrList = None,
    additional_paths: StrList = None,
    scientific: bool = False,
    summary_only: bool = False,
    issues_only: bool = False,
    max_items: int | None = None,
) -> dict[str, Any]:
    """Check local sizes and SHA-256 against manifest.json, optionally validate NetCDF.

    For reconciliation pass plans as JSON file paths, additional_paths for other
    manifests and scientific=True for a combined audit. Do not pass plan IDs.
    """
    with s.tool_errors():
        target = str(s.check_allowed_path(path))
        p_list = s._normalize_str_list(plans)
        add_list = s._normalize_str_list(additional_paths)
        if p_list:
            if validate_netcdf or local_roots:
                raise ValueError("Use scientific and manifest paths for reconciliation")
            p_checked = [str(s.check_allowed_path(p)) for p in p_list]
            a_checked = [str(s.check_allowed_path(a)) for a in (add_list or [])]
            rec = await _run(reconcile, [target, *a_checked], p_checked, scientific)
            if isinstance(rec.get("verification"), dict):
                rec["verification"] = _trim_items(
                    rec["verification"],
                    "results",
                    summary_only=summary_only,
                    issues_only=issues_only,
                    max_items=max_items,
                    issue_pred=lambda r: r.get("status") not in ("ok", "size_ok"),
                )
            return rec
        if add_list or scientific:
            raise ValueError("Reconciliation requires plans")
        cl = CMIPClient(local_roots=s.check_allowed_roots(local_roots))
        res = s.dump(await _run(cl.verify, target, validate_netcdf=validate_netcdf))
        return _trim_items(
            res,
            "results",
            summary_only=summary_only,
            issues_only=issues_only,
            max_items=max_items,
            issue_pred=lambda r: r.get("status") not in ("ok", "size_ok"),
        )

@mcp.tool()
async def diagnose_download(
    path: str,
    summary_only: bool = False,
    issues_only: bool = False,
    max_items: int | None = None,
) -> dict[str, Any]:
    """Inspect file states, retry times and throughput without downloading."""
    with s.tool_errors():
        data = await _run(diagnose, s.check_allowed_path(path))
        return _trim_items(
            data,
            "files",
            summary_only=summary_only,
            issues_only=issues_only,
            max_items=max_items,
            issue_pred=lambda f: f.get("state") not in ("VERIFIED", "COMPLETE"),
        )

@mcp.tool()
async def repair_download(
    path: str, dry_run: bool = True, confirm_large: bool = False, validate_netcdf: bool = False
) -> dict[str, Any]:
    """Reconcile the saved queue. Inspect dry run before starting background repair."""
    with s.tool_errors():
        target = s.check_allowed_path(path)
        p = await _run(repair_plan, target, None if confirm_large else 10, defer_checks=True)
        if status := ("dry_run" if dry_run else transfer_blocker(p)):
            return dict(status=status, plan=s.dump(p))
        cfg = m.DownloadConfig(segmented=True, recovery_rounds=5, validate_netcdf=validate_netcdf)
        return dict(status="started", job=s.dump(await _run(CMIPClient().start_job, p, cfg)))

@mcp.tool()
async def audit_scientific_data(
    path: str,
    local_roots: StrList = None,
    summary_only: bool = False,
    issues_only: bool = False,
    max_items: int | None = None,
) -> dict[str, Any]:
    """Inspect local CF coordinates, calendar, coverage and gaps without downloading."""
    with s.tool_errors():
        target = s.check_allowed_path(path)
        roots = s.check_allowed_roots(local_roots)
        data = await _run(scientific_audit, target, local_roots=roots)
        return _trim_items(
            data,
            "files",
            summary_only=summary_only,
            issues_only=issues_only,
            max_items=max_items,
            issue_pred=lambda f: bool(f.get("issues")),
        )

@mcp.tool()
async def audit_local_files(
    path: str, proxy: str | None = None, node: m.NodeName = "auto"
) -> dict[str, Any]:
    """Audit manifest.json against STAC with CMIP6 Solr version fallback."""
    with s.tool_errors():
        target = s.check_allowed_path(path)
        async with CMIPClient(node=node, proxy=proxy) as cl:
            return s.dump(await cl.audit(target))

@s.tool(params=s.Q_PLAN)
async def export_download_list(
    fmt: m.ExportFormat = "urls",
    output_file: str | None = None,
    batch_size: int | None = None,
    overwrite: bool = False,
    **kw: Any,
) -> dict[str, Any]:
    """Export CSV, IDM text batches, URLs, aria2c, wget, Globus, OPeNDAP or Kerchunk."""
    with s.tool_errors():
        out_dir = str(s.check_allowed_path(kw["output_dir"]))
        out_target: Path | None = None
        if output_file is not None:
            out_target = s.check_allowed_path(output_file)
            if not overwrite and (out_target.exists() or out_target.is_symlink()):
                raise ValueError(
                    f"Output file already exists: {out_target} (pass overwrite=True to replace)"
                )
        async with s.client_from(kw) as cl:
            p = await cl.plan(s.make_query(kw), output_dir=out_dir, layout=kw["layout"])
            content = await _run(
                cl.export, p, fmt=fmt, output_path=out_target,
                batch_size=batch_size, overwrite=overwrite,
            )
        is_batch = bool(batch_size or (fmt == "idm" and out_target))
        lines = content.splitlines()
        count = (
            len(lines)
            if not batch_size and fmt in ("urls", "opendap", "kerchunk", "globus")
            else p.files_to_download
        )
        cap = 20 if out_target is not None else 200
        truncated = bool(not is_batch and len(lines) > cap)
        return {
            "format": fmt,
            "output_file": str(out_target) if out_target else None,
            "batch_files": lines if is_batch else [],
            "file_count": count,
            "content": "\n".join(lines[:cap]) if truncated else content,
            **(
                {
                    "content_truncated": True,
                    "total_lines": len(lines),
                    **(
                        {"hint": "Pass output_file to write the full list to disk."}
                        if out_target is None
                        else {}
                    ),
                }
                if truncated
                else {}
            ),
        }

@s.tool(params=s.Q_CLOUD)
async def search_cloud_mirrors(
    provider: m.CloudProvider = "all", project: m.Project = "cmip6", **kw: Any
) -> dict[str, Any]:
    """Search third-party Pangeo GCS & AWS CMIP6 cloud Zarr mirrors (cached locally)."""
    p = {**kw, "project": project}
    with s.tool_errors():
        async with CMIPClient(proxy=kw["proxy"]) as cl:
            res = await cl.search_cloud(s.make_query(p), provider=provider, refresh=kw["refresh"])
        return s.dump(res)


@s.tool(params=(*s.Q_FULL, "proxy", "node"))
async def manage_catalog(
    action: Literal[
        "offline", "refresh", "cv", "sync_cv",
        "subscribe", "subscriptions", "check_subscriptions",
    ],
    name: str | None = None,
    **kw: Any,
) -> dict[str, Any]:
    """Query offline cache, refresh snapshots, sync/read WCRP CVs, or manage notify-only alerts."""
    with s.tool_errors():
        if action in ("cv", "sync_cv"):
            if kw["project"] == "all":
                raise ValueError("Choose project='cmip7' or project='cmip6' for CV actions.")
            proj: m.SingleProject = kw["project"]
            if action == "cv":
                rec = await _run(load_cv, proj)
                if rec is None:
                    raise FileNotFoundError(
                        f"No cached CV for {proj}. "
                        "Run action='sync_cv' or `cmipget catalog sync-cv`."
                    )
                return rec
            return await sync_cv(proj, proxy=kw["proxy"])
        if action == "offline":
            return await _run(query_offline_cache, s.make_query(kw))
        if action == "refresh":
            async with s.client_from(kw) as cl:
                snap = await cl.cached_search(s.make_query(kw), refresh=True)
            diff = diff_snapshots(snap["previous"], snap) if snap.get("previous") else None
            return {**{k: v for k, v in snap.items() if k != "previous"}, "diff": diff}
        if action == "subscribe":
            if not name:
                raise ValueError("Subscription name is required for action='subscribe'")
            return await _run(SubscriptionStore().add, name, s.make_query(kw))
        if action == "subscriptions":
            return {"subscriptions": await _run(SubscriptionStore().list)}
        async with s.client_from(kw) as cl:
            rep = await cl.check_subscriptions(names=[name] if name else None)
        return {"results": rep}


@mcp.tool()
async def prune_jobs(
    older_than_days: float = 14.0, clean_orphans: bool = False, dry_run: bool = True
) -> dict[str, Any]:
    """Preview or remove old finished job folders and orphaned .transfers directories."""
    with s.tool_errors():
        if not math.isfinite(older_than_days) or older_than_days < 0:
            raise ValueError("older_than_days must be finite and >= 0")
        return await _run(
            prune_jobs_store,
            older_than_days=older_than_days,
            clean_orphans=clean_orphans,
            dry_run=dry_run,
        )


@mcp.tool()
async def adopt_local_files(
    output_dir: str = "./cmip_data",
    urls_file: str | None = None,
    project: m.SingleProject = "cmip6",
    layout: m.Layout = "compact",
    compute_checksums: bool = False,
    local_roots: StrList = None,
    mirrors: StrList = None,
) -> dict[str, Any]:
    """Adopt an existing local NetCDF directory and/or URL list into manifest.json."""
    with s.tool_errors():
        out_dir = s.check_allowed_path(output_dir)
        u_path = s.check_allowed_path(urls_file) if urls_file else None
        cl = CMIPClient(
            mirrors=s._normalize_str_list(mirrors),
            local_roots=s.check_allowed_roots(local_roots),
        )
        p = await _run(
            cl.adopt,
            out_dir,
            urls_file=u_path,
            project=project,
            layout=layout,
            compute_checksums=compute_checksums,
        )
        return s.dump(p)


@mcp.tool()
async def generate_citations(
    path: str,
    fmt: CiteFormat = "markdown",
    lock_output: str | None = None,
) -> dict[str, Any]:
    """Generate paper-ready dataset & software citations and optional deterministic cmipget.lock."""
    with s.tool_errors():
        target = s.check_allowed_path(path)
        lock_p = s.check_allowed_path(lock_output) if lock_output else None
        data = await _run(build_citations, target)
        if lock_p is not None:
            await _run(export_lockfile, target, output_path=lock_p)
        return {
            **data,
            "format": fmt,
            "rendered": render_citations(data, fmt),
            "lock_file": str(lock_p) if lock_p else None,
        }


@mcp.tool()
async def reproduce_lockfile(
    lockfile: str,
    output_dir: str = "./cmip_data",
    layout: m.Layout | None = None,
    max_total_gb: float = 10.0,
    allow_retracted: bool = False,
    freeze_plan: bool = False,
    mirrors: StrList = None,
    local_roots: StrList = None,
    proxy: str | None = None,
    node: m.NodeName = "auto",
) -> dict[str, Any]:
    """Build a safe download plan reproducing exact pinned dataset versions from cmipget.lock."""
    with s.tool_errors():
        if not math.isfinite(max_total_gb) or max_total_gb < 0:
            raise ValueError(f"max_total_gb must be finite and >= 0, got {max_total_gb}")
        lf = s.check_allowed_path(lockfile)
        out_dir = s.check_allowed_path(output_dir)
        cl = CMIPClient(
            node=node,
            proxy=proxy,
            mirrors=s._normalize_str_list(mirrors),
            local_roots=s.check_allowed_roots(local_roots),
        )
        async with cl:
            p = await cl.reproduce(
                lf,
                output_dir=out_dir,
                layout=layout,
                max_total_gb=max_total_gb,
                allow_retracted=allow_retracted,
            )
        res = s.dump(p)
        if freeze_plan and p.files:
            blocker = transfer_blocker(p)
            if blocker == "insufficient_disk_space":
                res["status"] = blocker
            else:
                res["plan_id"] = await _run(operations.freeze, p)
        return res
