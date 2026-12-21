from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer
from rich.table import Table

from cmipget.cli.common import (
    _build_query,
    _emit_error,
    _emit_json,
    _print_hints_and_warnings,
    cloud_app,
    console,
    err_console,
)
from cmipget.client import CMIPClient
from cmipget.models import (
    CloudProvider,
    Layout,
    Project,
)
from cmipget.transfer.cloud import CloudUnavailableError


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
