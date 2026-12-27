from __future__ import annotations

from typing import Annotated, Any

import typer

from cmipget.cli import common as c
from cmipget.models import CloudProvider, Project
from cmipget.transfer.cloud import CloudUnavailableError

_CMIP6 = c.opt(Project, "cmip6", "-p", "--project")
_GCS = c.opt(CloudProvider, "gcs", "--provider")
_COLS = ("Provider", "Model", "Experiment", "Table", "Var", "Member", "Grid", "Zarr URI")

@c.cmd(c.cloud_app, "search", opts=("project", *c.CLOUD_OPTS), overrides={"project": _CMIP6})
def cloud_search(**kw: Any) -> Any:
    """Search Pangeo GCS / AWS CMIP6 cloud Zarr mirrors."""
    q = c.build_query(kw, json_out=kw["json_out"])
    res = c.client_from(kw).search_cloud_sync(q, provider=kw["provider"], refresh=kw["refresh"])
    if kw["json_out"]:
        return res
    rows = [
        (s.provider, s.source_id, s.experiment_id, s.table_id,
         s.variable_id, s.member_id, s.grid_label, s.zstore)
        for s in res.stores
    ]
    c.table(f"Cloud Zarr Stores (matched {res.total_matched}, shown {res.returned})", _COLS, rows)
    c.print_hints([], [], res.notices)

@c.cmd(
    c.cloud_app, "download", opts=("output", "project", *c.CLOUD_OPTS, "years", "layout", "yes"),
    overrides={"project": _CMIP6, "provider": _GCS},
)
def cloud_download(
    max_stores: Annotated[int, typer.Option("--max-stores", min=0)] = 5, **kw: Any
) -> Any:
    """Materialize Pangeo CMIP6 cloud Zarr stores to local NetCDF4 (needs cmipget\\[cloud])."""
    jo = kw["json_out"]
    q, client = c.build_query(kw, json_out=jo), c.client_from(kw)
    res = client.search_cloud_sync(q, provider=kw["provider"], refresh=kw["refresh"])
    if not res.stores:
        if jo:
            return {"status": "no_matches", "exported": [], "failed": [], "notices": res.notices}
        c.console.print("[yellow]No matching cloud Zarr stores found.[/yellow]")
        return c.print_hints([], [], res.notices)
    if not kw["yes"] and len(res.stores) > max_stores:
        if jo:
            c.emit_json({
                "status": "confirmation_required", "matched_stores": len(res.stores),
                "max_stores": max_stores, "stores": [c.dump(s) for s in res.stores],
                "notices": res.notices,
            })
        else:
            c.err_console.print(
                f"[red]{len(res.stores)} cloud stores matched, exceeding --max-stores={max_stores}."
                " Re-run with --yes or raise --max-stores.[/red]"
            )
        raise typer.Exit(2)
    exported, failed = [], []
    for st in res.stores:
        try:
            exported.append(
                client.download_cloud_store_sync(
                    st, output_dir=kw["output"], layout=kw["layout"], years=kw["years"]
                )
            )
        except CloudUnavailableError:
            raise
        except Exception as exc:
            failed.append({"zstore": st.zstore, "provider": st.provider, "error": str(exc)})
    if jo:
        c.emit_json({
            "status": c.dl_status(len(exported), 0, len(failed)),
            "exported": exported, "failed": failed, "notices": res.notices,
        })
    else:
        c.console.print(
            f"Exported [green]{len(exported)}[/green] cloud Zarr store(s) to {kw['output']} "
            f"([red]{len(failed)} failed[/red])"
        )
        c.print_hints([], [], res.notices)
    if failed:
        raise typer.Exit(1)
