from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Annotated, Literal

import httpx
import typer
from rich.markup import escape as rich_escape
from rich.table import Table

from cmipget import operations
from cmipget.cli.common import (
    _build_query,
    _emit_error,
    _emit_json,
    _fmt_size,
    _print_hints_and_warnings,
    app,
    console,
)
from cmipget.client import CMIPClient
from cmipget.discovery.requirements import read_requirements
from cmipget.models import (
    Layout,
    NodeName,
    Project,
    SingleProject,
)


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
