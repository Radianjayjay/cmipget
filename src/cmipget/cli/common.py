from __future__ import annotations

import json
from typing import Annotated, Any, NoReturn

import typer
from rich.console import Console
from rich.markup import escape as rich_escape

from cmipget import __version__
from cmipget.models import (
    Project,
    Query,
)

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
