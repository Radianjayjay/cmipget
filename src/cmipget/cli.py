from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn

import httpx
import typer
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TransferSpeedColumn,
)
from rich.table import Table

from cmipget import __version__, operations
from cmipget.client import CMIPClient
from cmipget.cloud import CloudUnavailableError
from cmipget.dashboard import render, serve
from cmipget.diagnostics import doctor as diagnose_environment
from cmipget.jobs import control
from cmipget.models import (
    CloudProvider,
    DownloadConfig,
    ExportFormat,
    Layout,
    NodeName,
    Project,
    Query,
    SingleProject,
)
from cmipget.planner import reconcile
from cmipget.recovery import diagnose, repair_plan
from cmipget.report import render_report
from cmipget.report import report as acquisition_report
from cmipget.requirements import read_requirements
from cmipget.science import scientific_audit
from cmipget.skill_helper import SkillTarget, install_skill, render_mcp_config, show_skill

app = typer.Typer(
    name="cmipget",
    no_args_is_help=True,
    help="Agent-ready CMIP7 & CMIP6 climate data downloader (ESGF-NG STAC).",
)
cloud_app = typer.Typer(
    no_args_is_help=True,
    help="Search or materialize CMIP6 cloud Zarr mirrors (Pangeo GCS / AWS).",
)
jobs_app = typer.Typer(no_args_is_help=True, help="Manage background download jobs.")
mcp_app = typer.Typer(help="Start MCP stdio server or print client config.")
skill_app = typer.Typer(no_args_is_help=True, help="Inspect or install the cmipget-agent Skill.")

app.add_typer(cloud_app, name="cloud")
app.add_typer(jobs_app, name="jobs")
app.add_typer(mcp_app, name="mcp")
app.add_typer(skill_app, name="skill")

console = Console()
err_console = Console(stderr=True)


def _fmt_size(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "?"
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024
    return f"{num_bytes} B"


def _emit_json(payload: Any) -> None:
    if hasattr(payload, "model_dump"):
        payload = payload.model_dump(mode="json")
    typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))


def _emit_error(msg: str, *, json_out: bool, code: int = 1) -> NoReturn:
    if json_out:
        _emit_json({"status": "error", "error": msg})
    else:
        err_console.print(f"[red]{rich_escape(msg)}[/red]")
    raise typer.Exit(code)


def _build_query(
    project: Project,
    model: list[str] | None,
    experiment: list[str] | None,
    variable: list[str] | None,
    frequency: list[str] | None,
    realm: list[str] | None,
    branding: list[str] | None,
    region: list[str] | None,
    table: list[str] | None,
    variant: list[str] | None,
    grid: list[str] | None,
    activity: list[str] | None,
    institution: list[str] | None,
    years: str | None,
    one_member: bool,
    limit: int,
    *,
    probe_missing: bool = False,
    require_complete: bool = False,
    with_cell_measures: bool = False,
    solr_search: bool = False,
    json_out: bool = False,
) -> Query:
    try:
        return Query(
            project=project,
            source_id=model or [],
            experiment_id=experiment or [],
            variable_id=variable or [],
            frequency=frequency or [],
            realm=realm or [],
            branding_suffix=branding or [],
            region=region or [],
            table_id=table or [],
            variant_label=variant or [],
            grid_label=grid or [],
            activity_id=activity or [],
            institution_id=institution or [],
            years=years,
            one_member=one_member,
            probe_missing=probe_missing,
            require_complete=require_complete,
            with_cell_measures=with_cell_measures,
            solr_search=solr_search,
            limit=limit,
        )
    except ValueError as exc:
        _emit_error(f"Invalid query: {exc}", json_out=json_out, code=2)


def _print_hints_and_warnings(
    hints: list[Any],
    warnings: list[Any],
    notices: list[str] | None = None,
) -> None:
    for w in warnings:
        console.print(
            f"[yellow]Ambiguity ({rich_escape(str(w.field))}):[/yellow] {w.distinct_count} values "
            f"({rich_escape(', '.join(w.top_values[:4]))}). {rich_escape(str(w.suggestion))}"
        )
    for h in hints:
        sugg = f" -> try {h.suggested_values}" if h.suggested_values else ""
        console.print(
            f"[cyan]Hint ({rich_escape(str(h.field))}={rich_escape(str(h.value))}):[/cyan] "
            f"{rich_escape(str(h.message))}{rich_escape(sugg)}"
        )
    for note in notices or []:
        console.print(f"[magenta]Notice:[/magenta] {rich_escape(note)}")


@app.callback(invoke_without_command=True)
def _root_callback(
    version: Annotated[bool, typer.Option("--version", "-V", help="Show version.")] = False,
) -> None:
    if version:
        typer.echo(__version__)
        raise typer.Exit(0)


@app.command()
def facets(
    project: Annotated[SingleProject, typer.Option("-p", "--project")] = "cmip7",
    fields: Annotated[list[str] | None, typer.Option("--field", help="Facet fields.")] = None,
    model: Annotated[list[str] | None, typer.Option("-m", "--model")] = None,
    experiment: Annotated[list[str] | None, typer.Option("-e", "--experiment")] = None,
    variable: Annotated[list[str] | None, typer.Option("-v", "--variable")] = None,
    frequency: Annotated[list[str] | None, typer.Option("-f", "--frequency")] = None,
    realm: Annotated[list[str] | None, typer.Option("-r", "--realm")] = None,
    table: Annotated[list[str] | None, typer.Option("-t", "--table")] = None,
    node: Annotated[NodeName, typer.Option("--node")] = "auto",
    proxy: Annotated[str | None, typer.Option("--proxy")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List available CMIP7/CMIP6 models, experiments, variables, and frequencies."""
    q = _build_query(
        project,
        model,
        experiment,
        variable,
        frequency,
        realm,
        None,
        None,
        table,
        None,
        None,
        None,
        None,
        None,
        False,
        50,
        json_out=json_out,
    )
    try:
        res = CMIPClient(node=node, proxy=proxy).facets_sync(
            project=project, fields=fields, query=q
        )
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError, ImportError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json(res)
        return
    console.print(f"[bold]{res.project}[/bold] facets via [green]{res.node}[/green] ({res.source})")
    for w in res.warnings:
        console.print(f"[yellow]Warning:[/yellow] {rich_escape(w)}")
    for fname, buckets in res.facets.items():
        tbl = Table(title=f"{fname} ({len(buckets)})")
        tbl.add_column("Value")
        tbl.add_column("Count", justify="right")
        for b in buckets[:40]:
            tbl.add_row(b.value, str(b.count) if b.count is not None else "-")
        console.print(tbl)


@app.command()
def check(
    terms: Annotated[list[str] | None, typer.Argument(help="Terms or phrases to resolve.")] = None,
    project: Annotated[Project, typer.Option("-p", "--project")] = "cmip7",
    model: Annotated[list[str] | None, typer.Option("-m", "--model")] = None,
    experiment: Annotated[list[str] | None, typer.Option("-e", "--experiment")] = None,
    variable: Annotated[list[str] | None, typer.Option("-v", "--variable")] = None,
    frequency: Annotated[list[str] | None, typer.Option("-f", "--frequency")] = None,
    realm: Annotated[list[str] | None, typer.Option("-r", "--realm")] = None,
    branding: Annotated[list[str] | None, typer.Option("-b", "--branding")] = None,
    region: Annotated[list[str] | None, typer.Option("--region")] = None,
    table: Annotated[list[str] | None, typer.Option("-t", "--table")] = None,
    node: Annotated[NodeName, typer.Option("--node")] = "auto",
    proxy: Annotated[str | None, typer.Option("--proxy")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Resolve CN/EN climate terms and validate CMIP6/CMIP7 query parameters."""
    client = CMIPClient(node=node, proxy=proxy)
    target_proj: SingleProject = "cmip7" if project == "all" else project
    has_query = any([model, experiment, variable, frequency, realm, branding, region, table])
    q = (
        _build_query(
            project,
            model,
            experiment,
            variable,
            frequency,
            realm,
            branding,
            region,
            table,
            None,
            None,
            None,
            None,
            None,
            False,
            5,
            json_out=json_out,
        )
        if has_query
        else None
    )
    try:
        resolved = client.resolve_terms_sync(terms or [], project=target_proj) if terms else []
        check_res = client.check_sync(q) if q is not None else None
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError, ImportError) as exc:
        _emit_error(str(exc), json_out=json_out)

    if json_out:
        _emit_json(
            {
                "project": target_proj,
                "resolved": [r.model_dump(mode="json") for r in resolved],
                "check": check_res.model_dump(mode="json") if check_res else None,
            }
        )
        return

    if resolved:
        tbl = Table(title=f"Term Resolution ({target_proj})")
        tbl.add_column("Input")
        tbl.add_column("Field")
        tbl.add_column("Matches")
        tbl.add_column("Source")
        for r in resolved:
            tbl.add_row(r.input_term, r.field, ", ".join(r.matches) or "-", r.source)
        console.print(tbl)

    if check_res is not None:
        console.print(f"Matched datasets: [bold]{check_res.total_matched}[/bold]")
        _print_hints_and_warnings(check_res.hints, check_res.warnings, check_res.notices)


@app.command()
def search(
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
    limit: Annotated[int, typer.Option("--limit")] = 50,
    node: Annotated[NodeName, typer.Option("--node")] = "auto",
    proxy: Annotated[str | None, typer.Option("--proxy")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Search ESGF-NG STAC for CMIP7/CMIP6 datasets."""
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
    try:
        res = CMIPClient(node=node, proxy=proxy).search_sync(q)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError, ImportError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json(res)
        return

    tbl = Table(title=f"Datasets (matched {res.total_matched}, shown {res.returned})")
    tbl.add_column("Project")
    tbl.add_column("Model")
    tbl.add_column("Experiment")
    tbl.add_column("Var")
    tbl.add_column("Branding / Table")
    tbl.add_column("Freq")
    tbl.add_column("Variant")
    tbl.add_column("Files", justify="right")
    tbl.add_column("Size", justify="right")
    for d in res.datasets:
        tbl.add_row(
            d.project,
            d.source_id or "-",
            d.experiment_id or "-",
            d.variable_id or "-",
            d.branding_suffix or d.table_id or "-",
            d.frequency or "-",
            d.variant_label or "-",
            str(len(d.files)),
            _fmt_size(d.total_size_bytes),
        )
    console.print(tbl)
    _print_hints_and_warnings(res.hints, res.warnings, res.notices)


@app.command()
def plan(
    action: Annotated[Literal["create", "inspect", "approve"] | None, typer.Argument()] = None,
    plan_id: Annotated[str | None, typer.Argument()] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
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
    max_gb: Annotated[float | None, typer.Option("--max-gb", min=0.0)] = 10.0,
    node: Annotated[NodeName, typer.Option("--node")] = "auto",
    proxy: Annotated[str | None, typer.Option("--proxy")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
    requirements: Annotated[Path | None, typer.Option("--requirements")] = None,
) -> None:
    """Preview a query, create a frozen plan, or inspect and approve its ID."""
    if action in ("inspect", "approve"):
        try:
            p, approved = operations.saved(plan_id or "", approve=action == "approve", yes=yes)
        except (ValueError, OSError) as exc:
            _emit_error(str(exc), json_out=json_out)
        _emit_json(dict(plan_id=plan_id, approved=approved, plan=p.model_dump(mode="json")))
        return
    if plan_id or yes:
        _emit_error("Only plan approve accepts --yes. Check plan arguments.", json_out=json_out)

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
        p = CMIPClient(node=node, proxy=proxy, mirrors=mirror, local_roots=local_root).plan_sync(
            q, output_dir=output, layout=layout, max_total_gb=max_gb
        )
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError, ImportError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if action == "create":
        try:
            key = operations.freeze(p)
            approved = operations.saved(key)[1]
        except (ValueError, OSError) as exc:
            _emit_error(str(exc), json_out=json_out)
        _emit_json(dict(plan_id=key, approved=approved, plan=p.model_dump(mode="json")))
        return
    if json_out:
        _emit_json(p)
        return

    console.print(
        f"Plan: [bold]{p.files_to_download}[/bold] to download "
        f"({_fmt_size(p.bytes_to_download)}), {p.files_skipped} skipped "
        f"({p.files_reused_local} local pool), "
        f"free disk {_fmt_size(p.free_disk_bytes)} (disk_ok={p.disk_ok})"
    )
    for cell in p.coverage:
        console.print(str(cell), markup=False)
    if p.exceeds_limit:
        console.print(f"[red]{p.confirmation_reason()}[/red]")
    _print_hints_and_warnings(p.hints, p.warnings, p.notices)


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
        p.check_coverage()
    except ValueError as exc:
        _emit_error(str(exc), json_out=json_out, code=2)
    if p.files_to_download > 0 and not p.disk_ok:
        if json_out:
            _emit_json({"status": "insufficient_disk_space", "plan": p.model_dump(mode="json")})
        else:
            err_console.print("[red]Insufficient free disk space for planned download.[/red]")
        raise typer.Exit(2)

    if p.exceeds_limit:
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


@app.command("reconcile")
def reconcile_cmd(
    paths: Annotated[list[Path], typer.Argument()],
    plans: Annotated[list[Path], typer.Option("--plan")],
    scientific: Annotated[bool, typer.Option("--scientific")] = False,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Match manifests from multiple directories against one or more frozen plans."""
    try:
        result = reconcile(paths, plans, scientific)
    except (ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    _emit_json(result)
    if result["status"] != "ok":
        raise typer.Exit(1)


@app.command()
def verify(
    path: Annotated[Path, typer.Argument(help="Output directory or manifest.json path.")],
    level: Annotated[
        Literal["size", "checksum", "readable", "scientific"], typer.Option("--level")
    ] = "checksum",
    local_root: Annotated[list[str] | None, typer.Option("--local-root")] = None,
    check_netcdf: Annotated[bool, typer.Option("--check-netcdf")] = False,
    validate_cmd: Annotated[str | None, typer.Option("--validate-cmd")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Verify downloaded files against manifest.json."""
    try:
        report = CMIPClient(local_roots=local_root).verify(
            path,
            validate_netcdf=check_netcdf or level == "readable",
            validate_cmd=validate_cmd,
            size_only=level == "size",
        )
    except (FileNotFoundError, json.JSONDecodeError, ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)

    if level == "scientific":
        try:
            audit_result = scientific_audit(path, local_roots=local_root)
        except (ValueError, OSError) as exc:
            _emit_error(str(exc), json_out=json_out)
        _emit_json(dict(verification=report.model_dump(mode="json"), science=audit_result))
        if report.failed or audit_result["status"] != "ok":
            raise typer.Exit(1)
        return
    if json_out:
        _emit_json(report)
    else:
        passed = report.size_ok if level == "size" else report.ok
        label = "Size" if level == "size" else "SHA-256"
        console.print(
            f"{label} verified {passed}/{report.total} "
            f"({report.failed} failed, {report.no_checksum} unchecked)"
        )
    unavailable = report.checks_pending
    if unavailable and not json_out:
        err_console.print(f"Readability unavailable for {unavailable} files")
    if report.failed > 0 or (level == "readable" and unavailable):
        raise typer.Exit(1)


@app.command()
def adopt(
    output: Annotated[Path, typer.Argument()] = Path("./cmip_data"),
    urls_file: Annotated[Path | None, typer.Option("--urls-file")] = None,
    project: Annotated[SingleProject, typer.Option("-p", "--project")] = "cmip6",
    layout: Annotated[Layout, typer.Option("--layout")] = "compact",
    checksums: Annotated[bool, typer.Option("--checksums")] = False,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Adopt an existing CMIP directory and/or urls.txt/aria2c file into manifest.json."""
    try:
        p = CMIPClient().adopt(
            output, urls_file=urls_file, project=project, layout=layout, compute_checksums=checksums
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json(p)
    else:
        console.print(
            f"Adopted {p.output_dir}: {p.files_skipped} existing, {p.files_to_download} remaining"
        )


@app.command()
def audit(
    path: Annotated[Path, typer.Argument(help="Output directory or manifest.json path.")],
    scientific: Annotated[bool, typer.Option("--scientific")] = False,
    html_out: Annotated[Path | None, typer.Option("--html")] = None,
    local_root: Annotated[list[str] | None, typer.Option("--local-root")] = None,
    node: Annotated[NodeName, typer.Option("--node")] = "auto",
    proxy: Annotated[str | None, typer.Option("--proxy")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Audit manifest.json against STAC with CMIP6 Solr version fallback."""
    try:
        if scientific:
            result = scientific_audit(path, local_roots=local_root)
            if html_out and "coverage" in result:
                with html_out.open("x", encoding="utf8") as out:
                    out.write(render(result))
            _emit_json(result)
            if result["status"] != "ok":
                raise typer.Exit(1)
            return
        if html_out:
            raise ValueError("--html requires --scientific")
        report = CMIPClient(node=node, proxy=proxy).audit_sync(path)
    except typer.Exit:
        raise
    except (
        FileNotFoundError,
        json.JSONDecodeError,
        ValueError,
        RuntimeError,
        OSError,
        httpx.HTTPError,
        ImportError,
    ) as exc:
        _emit_error(str(exc), json_out=json_out)

    if json_out:
        _emit_json(report)
        return

    tbl = Table(title=f"Manifest Audit ({report.total} files)")
    tbl.add_column("File")
    tbl.add_column("Status")
    tbl.add_column("Source")
    tbl.add_column("Latest / Note")
    for r in report.results:
        note = r.latest_dataset_id or r.message or "-"
        tbl.add_row(r.filename, r.status, r.source or "-", note)
    console.print(tbl)
    cm_part = f", cloud_mirror={report.cloud_mirror}" if report.cloud_mirror else ""
    console.print(
        f"Summary: current={report.current}, superseded={report.superseded}, "
        f"retracted={report.retracted}, unindexed={report.unindexed}{cm_part}, "
        f"errors={report.errors}"
    )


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


@cloud_app.command("search")
def cloud_search(
    project: Annotated[Project, typer.Option("-p", "--project")] = "cmip6",
    model: Annotated[list[str] | None, typer.Option("-m", "--model")] = None,
    experiment: Annotated[list[str] | None, typer.Option("-e", "--experiment")] = None,
    variable: Annotated[list[str] | None, typer.Option("-v", "--variable")] = None,
    table: Annotated[list[str] | None, typer.Option("-t", "--table")] = None,
    variant: Annotated[list[str] | None, typer.Option("-rlzn", "--variant")] = None,
    grid: Annotated[list[str] | None, typer.Option("--grid")] = None,
    activity: Annotated[list[str] | None, typer.Option("--activity")] = None,
    institution: Annotated[list[str] | None, typer.Option("--institution")] = None,
    one_member: Annotated[bool, typer.Option("--one-member")] = False,
    limit: Annotated[int, typer.Option("--limit")] = 50,
    provider: Annotated[CloudProvider, typer.Option("--provider")] = "all",
    refresh: Annotated[bool, typer.Option("--refresh")] = False,
    proxy: Annotated[str | None, typer.Option("--proxy")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Search Pangeo GCS / AWS CMIP6 cloud Zarr mirrors."""
    q = _build_query(
        project,
        model,
        experiment,
        variable,
        None,
        None,
        None,
        None,
        table,
        variant,
        grid,
        activity,
        institution,
        None,
        one_member,
        limit,
        json_out=json_out,
    )
    try:
        res = CMIPClient(proxy=proxy).search_cloud_sync(q, provider=provider, refresh=refresh)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError, ImportError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json(res)
        return

    tbl = Table(title=f"Cloud Zarr Stores (matched {res.total_matched}, shown {res.returned})")
    tbl.add_column("Provider")
    tbl.add_column("Model")
    tbl.add_column("Experiment")
    tbl.add_column("Table")
    tbl.add_column("Var")
    tbl.add_column("Member")
    tbl.add_column("Grid")
    tbl.add_column("Zarr URI")
    for s in res.stores:
        tbl.add_row(
            s.provider,
            s.source_id,
            s.experiment_id,
            s.table_id,
            s.variable_id,
            s.member_id,
            s.grid_label,
            s.zstore,
        )
    console.print(tbl)
    _print_hints_and_warnings([], [], res.notices)


@cloud_app.command("download")
def cloud_download(
    output: Annotated[Path, typer.Option("-o", "--output")] = Path("./cmip_data"),
    project: Annotated[Project, typer.Option("-p", "--project")] = "cmip6",
    model: Annotated[list[str] | None, typer.Option("-m", "--model")] = None,
    experiment: Annotated[list[str] | None, typer.Option("-e", "--experiment")] = None,
    variable: Annotated[list[str] | None, typer.Option("-v", "--variable")] = None,
    table: Annotated[list[str] | None, typer.Option("-t", "--table")] = None,
    variant: Annotated[list[str] | None, typer.Option("-rlzn", "--variant")] = None,
    grid: Annotated[list[str] | None, typer.Option("--grid")] = None,
    activity: Annotated[list[str] | None, typer.Option("--activity")] = None,
    institution: Annotated[list[str] | None, typer.Option("--institution")] = None,
    years: Annotated[str | None, typer.Option("-yr", "--years")] = None,
    one_member: Annotated[bool, typer.Option("--one-member")] = False,
    limit: Annotated[int, typer.Option("--limit")] = 50,
    layout: Annotated[Layout, typer.Option("--layout")] = "compact",
    max_stores: Annotated[int, typer.Option("--max-stores", min=0)] = 5,
    yes: Annotated[bool, typer.Option("-y", "--yes")] = False,
    provider: Annotated[CloudProvider, typer.Option("--provider")] = "gcs",
    refresh: Annotated[bool, typer.Option("--refresh")] = False,
    proxy: Annotated[str | None, typer.Option("--proxy")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Materialize Pangeo CMIP6 cloud Zarr stores to local NetCDF4 (needs cmipget\\[cloud])."""
    q = _build_query(
        project,
        model,
        experiment,
        variable,
        None,
        None,
        None,
        None,
        table,
        variant,
        grid,
        activity,
        institution,
        years,
        one_member,
        limit,
        json_out=json_out,
    )
    client = CMIPClient(proxy=proxy)
    try:
        res = client.search_cloud_sync(q, provider=provider, refresh=refresh)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError, ImportError) as exc:
        _emit_error(str(exc), json_out=json_out)

    if not res.stores:
        if json_out:
            _emit_json(
                {
                    "status": "no_matches",
                    "exported": [],
                    "failed": [],
                    "notices": res.notices,
                }
            )
        else:
            console.print("[yellow]No matching cloud Zarr stores found.[/yellow]")
            _print_hints_and_warnings([], [], res.notices)
        return

    if not yes and len(res.stores) > max_stores:
        if json_out:
            _emit_json(
                {
                    "status": "confirmation_required",
                    "matched_stores": len(res.stores),
                    "max_stores": max_stores,
                    "stores": [s.model_dump(mode="json") for s in res.stores],
                    "notices": res.notices,
                }
            )
        else:
            err_console.print(
                f"[red]{len(res.stores)} cloud stores matched, exceeding --max-stores={max_stores}."
                " Re-run with --yes or raise --max-stores.[/red]"
            )
        raise typer.Exit(2)

    exported: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for st in res.stores:
        try:
            exported.append(
                client.download_cloud_store_sync(st, output_dir=output, layout=layout, years=years)
            )
        except CloudUnavailableError as exc:
            _emit_error(str(exc), json_out=json_out)
        except Exception as exc:
            failed.append({"zstore": st.zstore, "provider": st.provider, "error": str(exc)})

    status = "completed" if not failed else ("failed" if not exported else "completed_with_errors")
    if json_out:
        _emit_json(
            {
                "status": status,
                "exported": exported,
                "failed": failed,
                "notices": res.notices,
            }
        )
    else:
        console.print(
            f"Exported [green]{len(exported)}[/green] cloud Zarr store(s) to {output} "
            f"([red]{len(failed)} failed[/red])"
        )
        _print_hints_and_warnings([], [], res.notices)
    if failed:
        raise typer.Exit(1)


@jobs_app.command("list")
def jobs_list(json_out: Annotated[bool, typer.Option("--json")] = False) -> None:
    """List background download jobs."""
    try:
        items = CMIPClient().list_jobs()
    except (ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json([j.model_dump(mode="json") for j in items])
        return
    tbl = Table(title="Background Jobs")
    tbl.add_column("Job ID")
    tbl.add_column("Status")
    tbl.add_column("Files")
    tbl.add_column("Output Dir")
    for j in items:
        tbl.add_row(j.job_id, j.status, f"{j.completed_files}/{j.total_files}", j.output_dir)
    console.print(tbl)


@jobs_app.command("status")
def jobs_status(
    job_id: Annotated[str, typer.Argument()],
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show status of a background download job."""
    try:
        j = CMIPClient().get_job(job_id)
    except (FileNotFoundError, ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json(j)
    else:
        console.print(f"{j.job_id}: {j.status} ({j.completed_files}/{j.total_files})")


@jobs_app.command("cancel")
def jobs_cancel(
    job_id: Annotated[str, typer.Argument()],
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Cancel a background download job."""
    try:
        j = CMIPClient().cancel_job(job_id)
    except (FileNotFoundError, ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json(j)
    else:
        console.print(f"Cancelled {j.job_id} ({j.status})")


@mcp_app.callback(invoke_without_command=True)
def mcp_default(ctx: typer.Context) -> None:
    """Start the cmipget stdio MCP server (default when no subcommand is given)."""
    if ctx.invoked_subcommand is None:
        from cmipget.mcp_server import run_mcp_server

        run_mcp_server()


@mcp_app.command("config")
def mcp_config(
    command: Annotated[str, typer.Option("--command", help="uvx, cmipget, or python")] = "uvx",
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Print ready-to-paste MCP client configuration JSON."""
    _ = json_out
    _emit_json(render_mcp_config(command=command))


@skill_app.command("show")
def skill_show(json_out: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Print the bundled cmipget-agent SKILL.md."""
    try:
        content = show_skill()
    except (FileNotFoundError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json({"skill": "cmipget-agent", "content": content})
    else:
        sys.stdout.write(content)


@skill_app.command("install")
def skill_install(
    target: Annotated[SkillTarget, typer.Option("--target")] = "agents",
    dest_dir: Annotated[Path | None, typer.Option("--dir")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Install cmipget-agent skill into a local agent skills directory."""
    try:
        installed = install_skill(target=target, dest_dir=dest_dir)
    except (ValueError, FileNotFoundError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json({"target": target, "installed_path": str(installed)})
    else:
        console.print(f"Installed cmipget-agent skill to {installed}")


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
        if dry_run or not plan.disk_ok or plan.exceeds_limit:
            status = (
                "dry_run"
                if dry_run
                else ("insufficient_disk_space" if not plan.disk_ok else "confirmation_required")
            )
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
def dashboard(
    path: Annotated[Path | None, typer.Argument()] = None,
    port: Annotated[int, typer.Option("--port", min=1, max=65535)] = 8765,
    html_out: Annotated[Path | None, typer.Option("--html")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Monitor transfers on loopback, or export a snapshot without starting a server."""
    try:
        if not html_out and not json_out:
            serve(path, port)
            return
        data = diagnose(path or Path("./cmip_data"))
        if html_out:
            with html_out.open("x", encoding="utf8") as out:
                out.write(render(data))
        if json_out:
            _emit_json(data)
    except (OSError, ValueError, sqlite3.Error) as exc:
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


@app.command("config")
def config_cmd(
    action: Literal["export", "import"],
    path: Path,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Import or export portable defaults for cmipget run."""
    try:
        _emit_json(operations.transfer_settings(action, path))
    except (ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)


@app.command()
def doctor(
    path: Annotated[Path, typer.Argument()] = Path("."),
    plan_id: Annotated[str | None, typer.Option("--plan-id")] = None,
    offline: Annotated[bool, typer.Option("--offline")] = False,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Check storage, Python, catalogue connectivity and optional plan replicas."""
    try:
        _emit_json(asyncio.run(diagnose_environment(path, plan_id, offline)))
    except (ValueError, OSError, httpx.HTTPError) as exc:
        _emit_error(str(exc), json_out=json_out)


@app.command()
def report(
    path: Path,
    plan_id: Annotated[str | None, typer.Option("--plan-id")] = None,
    fmt: Annotated[Literal["markdown", "html"], typer.Option("--format")] = "markdown",
    out: Annotated[Path | None, typer.Option("-o", "--output")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Recheck file contents and generate a provenance report."""
    try:
        data = acquisition_report(path, plan_id)
        if out:
            with out.open("x", encoding="utf8") as fh:
                fh.write(render_report(data, fmt))
        if json_out:
            _emit_json(data)
        elif not out:
            typer.echo(render_report(data, fmt))
    except (ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)


@jobs_app.command("pause")
@jobs_app.command("resume")
@jobs_app.command("retry")
@jobs_app.command("priority")
def manage(
    ctx: typer.Context,
    job_id: str,
    level: Annotated[Literal["low", "normal", "high"] | None, typer.Argument()] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Request pause, resume, retry, or change the priority of a job."""
    try:
        if (ctx.info_name == "priority") != bool(level):
            raise ValueError("Only priority takes a level (low, normal or high)")
        _emit_json(control(job_id, level or str(ctx.info_name)))
    except (ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
