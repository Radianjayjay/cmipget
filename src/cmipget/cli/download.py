from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Annotated

import httpx
import typer
from rich.markup import escape as rich_escape
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TransferSpeedColumn,
)

from cmipget import operations
from cmipget.cli.common import (
    _build_query,
    _emit_error,
    _emit_json,
    _fmt_size,
    _print_hints_and_warnings,
    app,
    console,
    err_console,
)
from cmipget.client import CMIPClient
from cmipget.discovery.requirements import read_requirements
from cmipget.jobs.recovery import repair_plan
from cmipget.models import (
    DownloadConfig,
    ExportFormat,
    Layout,
    NodeName,
    Project,
)
from cmipget.planning.approval import transfer_blocker


@app.command()
def download(
    output: Annotated[Path, typer.Option("-o", "--output")] = Path("./cmip_data"),
    project: Annotated[Project, typer.Option("-p", "--project")] = "cmip7",
    model: Annotated[list[str] | None, typer.Option("-m", "--model")] = None,
    experiment: Annotated[list[str] | None, typer.Option("-e", "--experiment")] = None,
    variable: Annotated[list[str] | None, typer.Option("-v", "--variable")] = None,
    frequency: Annotated[list[str] | None, typer.Option("-f", "--frequency")] = None,
    realm: Annotated[list[str] | None, typer.Option("-r", "--realm")] = None,
    branding: Annotated[list[str] | None, typer.Option("-b", "--branding")] = None,
    region: Annotated[list[str] | None, typer.Option("--region")] = None,
    table: Annotated[list[str] | None, typer.Option("-t", "--table")] = None,
    variant: Annotated[list[str] | None, typer.Option("-rlzn", "--variant")] = None,
    grid: Annotated[list[str] | None, typer.Option("--grid")] = None,
    activity: Annotated[list[str] | None, typer.Option("--activity")] = None,
    institution: Annotated[list[str] | None, typer.Option("--institution")] = None,
    years: Annotated[str | None, typer.Option("-yr", "--years")] = None,
    one_member: Annotated[bool, typer.Option("--one-member")] = False,
    probe_missing: Annotated[bool, typer.Option("--probe-missing")] = False,
    complete: Annotated[bool, typer.Option("--complete")] = False,
    with_cell_measures: Annotated[bool, typer.Option("--with-cell-measures")] = False,
    solr_search: Annotated[bool, typer.Option("--solr-search")] = False,
    mirror: Annotated[list[str] | None, typer.Option("--mirror")] = None,
    local_root: Annotated[list[str] | None, typer.Option("--local-root")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 50,
    layout: Annotated[Layout, typer.Option("--layout")] = "compact",
    concurrency: Annotated[int, typer.Option("--concurrency")] = 4,
    segmented: Annotated[
        bool | None,
        typer.Option("--segmented/--no-segmented", help="Defaults on for background jobs."),
    ] = None,
    segments: Annotated[int, typer.Option("--segments")] = 4,
    segment_min_mb: Annotated[int, typer.Option("--segment-min-mb", min=1)] = 32,
    solr_fallback: Annotated[bool, typer.Option("--solr-fallback/--no-solr-fallback")] = True,
    check_netcdf: Annotated[bool, typer.Option("--check-netcdf")] = False,
    validate_cmd: Annotated[str | None, typer.Option("--validate-cmd")] = None,
    max_gb: Annotated[float | None, typer.Option("--max-gb", min=0.0)] = 10.0,
    yes: Annotated[bool, typer.Option("-y", "--yes", help="Bypass --max-gb limit.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    background: Annotated[bool, typer.Option("--background")] = False,
    rate_limit_kib: Annotated[int, typer.Option("--rate-limit-kib", min=0)] = 0,
    recovery_rounds: Annotated[int | None, typer.Option("--recovery-rounds", min=0, max=12)] = None,
    verify: Annotated[bool, typer.Option("--verify/--no-verify")] = True,
    node: Annotated[NodeName, typer.Option("--node")] = "auto",
    proxy: Annotated[str | None, typer.Option("--proxy")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
    requirements: Annotated[Path | None, typer.Option("--requirements")] = None,
) -> None:
    """Download CMIP7/CMIP6 files with resume, optional multi-segment Range, and SHA-256."""
    q = _build_query(
        project,
        model,
        experiment,
        variable,
        frequency,
        realm,
        branding,
        region,
        table,
        variant,
        grid,
        activity,
        institution,
        years,
        one_member,
        limit,
        probe_missing=probe_missing,
        require_complete=complete,
        with_cell_measures=with_cell_measures,
        solr_search=solr_search,
        json_out=json_out,
    )
    if requirements:
        try:
            q.requirements = read_requirements(requirements)
        except (ValueError, OSError) as exc:
            _emit_error(str(exc), json_out=json_out)
    try:
        cfg = DownloadConfig(
            node=node,
            concurrency=concurrency,
            rate_limit_kib=rate_limit_kib,
            proxy=proxy,
            verify_checksum=verify,
            recovery_rounds=(5 if background else 0)
            if recovery_rounds is None
            else recovery_rounds,
            segmented=background if segmented is None else segmented,
            segment_count=segments,
            segment_min_bytes=segment_min_mb * 1024 * 1024,
            solr_fallback=solr_fallback,
            validate_netcdf=check_netcdf,
            validate_cmd=validate_cmd,
        )
    except ValueError as exc:
        _emit_error(f"Invalid download config: {exc}", json_out=json_out, code=2)

    client = CMIPClient(node=node, proxy=proxy, mirrors=mirror, local_roots=local_root)
    try:
        p = client.plan_sync(
            q,
            output_dir=output,
            layout=layout,
            max_total_gb=None if yes else max_gb,
            verify_existing=verify,
        )
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError, ImportError) as exc:
        _emit_error(str(exc), json_out=json_out)

    if dry_run:
        if json_out:
            _emit_json({"status": "dry_run", "plan": p.model_dump(mode="json")})
        else:
            console.print(
                f"Dry run: {p.files_to_download} files ({_fmt_size(p.bytes_to_download)})"
            )
            _print_hints_and_warnings(p.hints, p.warnings, p.notices)
        return

    try:
        blocker = transfer_blocker(p)
    except ValueError as exc:
        _emit_error(str(exc), json_out=json_out, code=2)
    if blocker == "insufficient_disk_space":
        if json_out:
            _emit_json({"status": "insufficient_disk_space", "plan": p.model_dump(mode="json")})
        else:
            err_console.print("[red]Insufficient free disk space for planned download.[/red]")
        raise typer.Exit(2)

    if blocker == "confirmation_required":
        if json_out:
            _emit_json({"status": "confirmation_required", "plan": p.model_dump(mode="json")})
        else:
            err_console.print(
                f"[red]{p.confirmation_reason()} Confirm before re-running with --yes.[/red]"
            )
        raise typer.Exit(2)

    if background:
        try:
            job = client.start_job(p, cfg)
        except (ValueError, RuntimeError, OSError) as exc:
            _emit_error(str(exc), json_out=json_out)
        if json_out:
            _emit_json({"status": "started", "job": job.model_dump(mode="json")})
        else:
            console.print(f"Started background job [bold]{job.job_id}[/bold] (pid={job.pid})")
        return

    try:
        if json_out:
            report = client.download_sync(p, cfg)
            dl_status = (
                "completed"
                if report.failed == 0
                else (
                    "failed"
                    if report.downloaded == 0 and report.skipped == 0
                    else "completed_with_errors"
                )
            )
            _emit_json(
                {
                    "status": dl_status,
                    "notices": p.notices,
                    "report": report.model_dump(mode="json"),
                }
            )
            if report.failed > 0:
                raise typer.Exit(1)
            return

        _print_hints_and_warnings(p.hints, p.warnings, p.notices)
        with Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            DownloadColumn(),
            TransferSpeedColumn(),
            console=console,
        ) as progress:
            task_id = progress.add_task("Downloading", total=max(p.total_bytes, 1))

            def _cb(_c: int, _t: int, done_b: int, total_b: int, cur: str | None) -> None:
                progress.update(
                    task_id,
                    total=max(total_b, 1),
                    completed=done_b,
                    description=rich_escape(cur) if cur else "Downloading",
                )

            report = client.download_sync(p, cfg, on_progress=_cb)
    except typer.Exit:
        raise
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError, ImportError) as exc:
        _emit_error(str(exc), json_out=json_out)

    console.print(
        f"Done: [green]{report.downloaded} downloaded[/green], "
        f"{report.skipped} skipped, [red]{report.failed} failed[/red]. "
        f"Manifest: {report.manifest_path}"
    )
    if report.failed > 0:
        raise typer.Exit(1)


@app.command("export")
def export_cmd(
    output: Annotated[Path, typer.Option("-o", "--output")] = Path("./cmip_data"),
    fmt: Annotated[ExportFormat, typer.Option("--format")] = "urls",
    out_file: Annotated[Path | None, typer.Option("--out-file")] = None,
    project: Annotated[Project, typer.Option("-p", "--project")] = "cmip7",
    model: Annotated[list[str] | None, typer.Option("-m", "--model")] = None,
    experiment: Annotated[list[str] | None, typer.Option("-e", "--experiment")] = None,
    variable: Annotated[list[str] | None, typer.Option("-v", "--variable")] = None,
    frequency: Annotated[list[str] | None, typer.Option("-f", "--frequency")] = None,
    realm: Annotated[list[str] | None, typer.Option("-r", "--realm")] = None,
    branding: Annotated[list[str] | None, typer.Option("-b", "--branding")] = None,
    region: Annotated[list[str] | None, typer.Option("--region")] = None,
    table: Annotated[list[str] | None, typer.Option("-t", "--table")] = None,
    variant: Annotated[list[str] | None, typer.Option("-rlzn", "--variant")] = None,
    grid: Annotated[list[str] | None, typer.Option("--grid")] = None,
    activity: Annotated[list[str] | None, typer.Option("--activity")] = None,
    institution: Annotated[list[str] | None, typer.Option("--institution")] = None,
    years: Annotated[str | None, typer.Option("-yr", "--years")] = None,
    one_member: Annotated[bool, typer.Option("--one-member")] = False,
    probe_missing: Annotated[bool, typer.Option("--probe-missing")] = False,
    complete: Annotated[bool, typer.Option("--complete")] = False,
    with_cell_measures: Annotated[bool, typer.Option("--with-cell-measures")] = False,
    mirror: Annotated[list[str] | None, typer.Option("--mirror")] = None,
    local_root: Annotated[list[str] | None, typer.Option("--local-root")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 50,
    layout: Annotated[Layout, typer.Option("--layout")] = "compact",
    node: Annotated[NodeName, typer.Option("--node")] = "auto",
    proxy: Annotated[str | None, typer.Option("--proxy")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
    requirements: Annotated[Path | None, typer.Option("--requirements")] = None,
    batch_size: Annotated[int | None, typer.Option("--batch-size", min=1)] = None,
    solr_search: Annotated[bool, typer.Option("--solr-search")] = False,
) -> None:
    """Export CSV, IDM text batches, URLs, aria2c, wget, Globus, OPeNDAP or Kerchunk."""
    q = _build_query(
        project,
        model,
        experiment,
        variable,
        frequency,
        realm,
        branding,
        region,
        table,
        variant,
        grid,
        activity,
        institution,
        years,
        one_member,
        limit,
        probe_missing=probe_missing,
        solr_search=solr_search,
        require_complete=complete,
        with_cell_measures=with_cell_measures,
        json_out=json_out,
    )
    if requirements:
        try:
            q.requirements = read_requirements(requirements)
        except (ValueError, OSError) as exc:
            _emit_error(str(exc), json_out=json_out)
    client = CMIPClient(node=node, proxy=proxy, mirrors=mirror, local_roots=local_root)
    try:
        p = client.plan_sync(q, output_dir=output, layout=layout)
        content = client.export(p, fmt=fmt, output_path=out_file, batch_size=batch_size)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError, ImportError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json(
            {
                "format": fmt,
                "out_file": str(out_file) if out_file else None,
                "batch_files": content.splitlines()
                if (batch_size or fmt == "idm" and out_file)
                else [],
                "content": content,
            }
        )
    elif out_file is None:
        sys.stdout.write(content)
    else:
        console.print(
            content if batch_size or fmt == "idm" else f"Exported {fmt} to {out_file}", markup=False
        )


@app.command()
def repair(
    path: Path,
    validate_cmd: Annotated[str | None, typer.Option("--validate-cmd")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    background: Annotated[bool, typer.Option("--background")] = False,
    check_netcdf: Annotated[bool, typer.Option("--check-netcdf")] = False,
    recovery_rounds: Annotated[int, typer.Option("--recovery-rounds", min=0, max=12)] = 5,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Reconcile a saved queue with disk and resume missing or damaged files."""
    try:
        plan = repair_plan(path, None if yes else 10, defer_checks=background or dry_run)
        status = "dry_run" if dry_run else transfer_blocker(plan)
        if status:
            _emit_json(dict(status=status, plan=plan.model_dump(mode="json")))
            if not dry_run:
                raise typer.Exit(2)
            return
        cfg = DownloadConfig(
            segmented=True,
            recovery_rounds=recovery_rounds,
            validate_netcdf=check_netcdf,
            validate_cmd=validate_cmd,
        )
        client = CMIPClient()
        if background:
            _emit_json(
                dict(status="started", job=client.start_job(plan, cfg).model_dump(mode="json"))
            )
        else:
            report = client.download_sync(plan, cfg)
            _emit_json(report)
            if report.failed:
                raise typer.Exit(1)
    except typer.Exit:
        raise
    except (ValueError, OSError, RuntimeError, sqlite3.Error, httpx.HTTPError) as exc:
        _emit_error(str(exc), json_out=json_out)


@app.command()
def run(
    plan_id: str,
    config: Annotated[Path | None, typer.Option("--config")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Start the approved plan in the background without new discovery."""
    try:
        job = operations.run_saved(plan_id, operations.settings(config))
    except (ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    _emit_json(dict(status="started", job=job.model_dump(mode="json")))
