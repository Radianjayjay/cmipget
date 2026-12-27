from __future__ import annotations

from typing import Annotated, Any, Literal

import typer
from rich.markup import escape as esc

from cmipget import operations
from cmipget.cli import common as c
from cmipget.models import SingleProject

_SPROJ = c.opt(SingleProject, "cmip7", "-p", "--project")
_F_OPTS = ("project", *c.FACET_OPTS, "node", "proxy", "json_out")
_C_OPTS = ("project", *c.FACET_OPTS[:5], "branding", "region", "table", "node", "proxy", "json_out")
_S_COLS = (
    "Project", "Model", "Experiment", "Var", "Branding / Table", "Freq", "Variant",
    ("Files", "right"), ("Size", "right"),
)

@c.cmd(c.app, opts=_F_OPTS, overrides={"project": _SPROJ})
def facets(
    fields: Annotated[list[str] | None, typer.Option("--field", help="Facet fields.")] = None,
    **kw: Any,
) -> Any:
    """List available CMIP7/CMIP6 models, experiments, variables, and frequencies."""
    q = c.build_query(kw, json_out=kw["json_out"])
    res = c.client_from(kw).facets_sync(project=kw["project"], fields=fields, query=q)
    if kw["json_out"]:
        return res
    c.console.print(
        f"[bold]{res.project}[/bold] facets via [green]{res.node}[/green] ({res.source})"
    )
    for w in res.warnings:
        c.console.print(f"[yellow]Warning:[/yellow] {esc(w)}")
    for fn, bkts in res.facets.items():
        rows = [(b.value, str(b.count) if b.count is not None else "-") for b in bkts[:40]]
        c.table(f"{fn} ({len(bkts)})", ("Value", ("Count", "right")), rows)

@c.cmd(c.app, opts=_C_OPTS)
def check(
    terms: Annotated[list[str] | None, typer.Argument(help="Terms or phrases to resolve.")] = None,
    **kw: Any,
) -> Any:
    """Resolve CN/EN climate terms and validate CMIP6/CMIP7 query parameters."""
    target = "cmip7" if kw["project"] == "all" else kw["project"]
    has_q = any(kw[k] for k in (*c.FACET_OPTS, "branding", "region"))
    q = c.build_query(kw, default_limit=5, json_out=kw["json_out"]) if has_q else None
    client = c.client_from(kw)
    res = client.resolve_terms_sync(terms or [], project=target) if terms else []
    chk = client.check_sync(q) if q is not None else None
    if kw["json_out"]:
        return {
            "project": target, "resolved": [c.dump(r) for r in res],
            "check": c.dump(chk) if chk else None,
        }
    if res:
        rows = [(r.input_term, r.field, ", ".join(r.matches) or "-", r.source) for r in res]
        c.table(f"Term Resolution ({target})", ("Input", "Field", "Matches", "Source"), rows)
    if chk is not None:
        c.console.print(f"Matched datasets: [bold]{chk.total_matched}[/bold]")
        c.print_hints(chk.hints, chk.warnings, chk.notices)

@c.cmd(c.app, opts=(*c.SEARCH_OPTS, "node", "proxy", "json_out"))
def search(**kw: Any) -> Any:
    """Search ESGF-NG STAC for CMIP7/CMIP6 datasets."""
    res = c.client_from(kw).search_sync(c.build_query(kw, json_out=kw["json_out"]))
    if kw["json_out"]:
        return res
    rows = [
        (d.project, d.source_id or "-", d.experiment_id or "-", d.variable_id or "-",
         d.branding_suffix or d.table_id or "-", d.frequency or "-", d.variant_label or "-",
         str(len(d.files)), c.fmt_size(d.total_size_bytes))
        for d in res.datasets
    ]
    c.table(f"Datasets (matched {res.total_matched}, shown {res.returned})", _S_COLS, rows)
    c.print_hints(res.hints, res.warnings, res.notices)

@c.cmd(c.app, opts=("output", *c.PLAN_OPTS, "max_gb"))
def plan(
    action: Annotated[Literal["create", "inspect", "approve"] | None, typer.Argument()] = None,
    plan_id: Annotated[str | None, typer.Argument()] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False, **kw: Any,
) -> Any:
    """Preview a query, create a frozen plan, or inspect and approve its ID."""
    if action in ("inspect", "approve"):
        p, ok = operations.saved(plan_id or "", approve=action == "approve", yes=yes)
        return c.emit_json(dict(plan_id=plan_id, approved=ok, plan=c.dump(p)))
    if plan_id or yes:
        raise ValueError("Only plan approve accepts --yes. Check plan arguments.")
    q = c.build_query(kw, json_out=kw["json_out"])
    p = c.client_from(kw).plan_sync(
        q, output_dir=kw["output"], layout=kw["layout"], max_total_gb=kw["max_gb"]
    )
    if action == "create":
        key = operations.freeze(p)
        return c.emit_json(dict(plan_id=key, approved=operations.saved(key)[1], plan=c.dump(p)))
    if kw["json_out"]:
        return p
    sz, free = c.fmt_size(p.bytes_to_download), c.fmt_size(p.free_disk_bytes)
    c.console.print(
        f"Plan: [bold]{p.files_to_download}[/bold] to download ({sz}), {p.files_skipped} skipped "
        f"({p.files_reused_local} local pool), free disk {free} (disk_ok={p.disk_ok})"
    )
    for cell in p.coverage:
        c.console.print(str(cell), markup=False)
    if p.exceeds_limit:
        c.console.print(f"[red]{p.confirmation_reason()}[/red]")
    c.print_hints(p.hints, p.warnings, p.notices)
