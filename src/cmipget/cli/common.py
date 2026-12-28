from __future__ import annotations

import functools
import inspect
import json
import sqlite3
import types
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, NoReturn, Union, get_args, get_origin, get_type_hints

import httpx
import typer
from rich.console import Console
from rich.markup import escape as esc
from rich.table import Table

from cmipget import models as m
from cmipget._version import __version__
from cmipget.client import CMIPClient

app = typer.Typer(
    name="cmipget", no_args_is_help=True,
    help="Agent-ready CMIP7 & CMIP6 climate data downloader (ESGF-NG STAC).",
)
_SUBS = (
    ("cloud", True, "Search or materialize CMIP6 cloud Zarr mirrors (Pangeo GCS / AWS)."),
    ("jobs", True, "Manage background download jobs."),
    ("mcp", False, "Start MCP stdio server or print client config."),
    ("skill", True, "Inspect or install the cmipget-agent Skill."),
)
cloud_app, jobs_app, mcp_app, skill_app = (
    typer.Typer(no_args_is_help=nh, help=h) for _, nh, h in _SUBS
)
for (_nm, _, _), _s in zip(_SUBS, (cloud_app, jobs_app, mcp_app, skill_app), strict=True):
    app.add_typer(_s, name=_nm)
console, err_console = Console(), Console(stderr=True)
JsonOpt = Annotated[bool, typer.Option("--json")]

def opt(typ: Any, default: Any, *flags: str, **kw: Any) -> tuple[Any, Any]:
    return Annotated[typ, typer.Option(*flags, **kw)], default

_LSHORT = dict(
    model="-m", experiment="-e", variable="-v", frequency="-f",
    realm="-r", branding="-b", table="-t", variant="-rlzn",
)
_LLONG = "region grid activity institution mirror local_root".split()
_BLONG = (
    "one_member probe_missing complete with_cell_measures "
    "solr_search dry_run background check_netcdf refresh scientific"
).split()
OPT_SPECS: dict[str, tuple[Any, Any]] = {
    **{k: opt(list[str] | None, None, s, f"--{k}") for k, s in _LSHORT.items()},
    **{k: opt(list[str] | None, None, f"--{k.replace('_', '-')}") for k in _LLONG},
    **{k: opt(bool, False, f"--{k.replace('_', '-')}") for k in _BLONG},
    "yes": opt(bool, False, "-y", "--yes"), "json_out": (JsonOpt, False),
    "output": opt(Path, Path("./cmip_data"), "-o", "--output"),
    "project": opt(m.Project, "cmip7", "-p", "--project"),
    "years": opt(str | None, None, "-yr", "--years"), "limit": opt(int, 50, "--limit"),
    "layout": opt(m.Layout, "compact", "--layout"), "node": opt(m.NodeName, "auto", "--node"),
    "max_gb": opt(float | None, 10.0, "--max-gb", min=0.0),
    "validate_cmd": opt(str | None, None, "--validate-cmd"),
    "proxy": opt(str | None, None, "--proxy"),
    "provider": opt(m.CloudProvider, "all", "--provider"),
    "requirements": opt(Path | None, None, "--requirements"),
    "html_out": opt(Path | None, None, "--html"),
    "plan_id": opt(str | None, None, "--plan-id"),
}
FACET_OPTS = tuple("model experiment variable frequency realm table".split())
SEARCH_OPTS = (
    "project", *FACET_OPTS[:5],
    *"branding region table variant grid activity institution years one_member "
    "probe_missing complete with_cell_measures solr_search limit".split(),
)
PLAN_OPTS = (*SEARCH_OPTS, *"mirror local_root layout node proxy json_out requirements".split())
CLOUD_OPTS = tuple(
    "model experiment variable table variant grid activity institution "
    "one_member limit provider refresh proxy json_out".split()
)
_ERRS = (
    ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError,
    ImportError, json.JSONDecodeError,
)
_QMAP = dict(
    model="source_id", experiment="experiment_id", variable="variable_id", frequency="frequency",
    realm="realm", branding="branding_suffix", region="region", table="table_id",
    variant="variant_label", grid="grid_label", activity="activity_id",
    institution="institution_id",
)

def _unwrap_opt_annotated(hint: Any) -> Any:
    """Undo Python 3.10's implicit Optional[Annotated[...]] wrapping on `= None` defaults."""
    if get_origin(hint) in (Union, types.UnionType):
        non_none = [a for a in get_args(hint) if a is not type(None)]
        if len(non_none) == 1 and get_origin(non_none[0]) is Annotated:
            return non_none[0]
    return hint


def cmd(
    group: typer.Typer, name: str | None = None, *,
    opts: Sequence[str] = (), overrides: dict[str, tuple[Any, Any]] | None = None,
    always_json: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        sig = inspect.signature(fn)
        res = {
            k: _unwrap_opt_annotated(v)
            for k, v in get_type_hints(fn, include_extras=True).items()
        }
        merged, kind = {**OPT_SPECS, **(overrides or {})}, inspect.Parameter.POSITIONAL_OR_KEYWORD
        base = [
            p.replace(annotation=res.get(p.name, p.annotation))
            for p in sig.parameters.values() if p.kind != inspect.Parameter.VAR_KEYWORD
        ]
        extra = [
            inspect.Parameter(k, kind, default=merged[k][1], annotation=merged[k][0]) for k in opts
        ]
        new_sig = sig.replace(parameters=[*base, *extra])

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            b = new_sig.bind(*args, **kwargs)
            b.apply_defaults()
            jo = bool(b.arguments.get("json_out", False))
            with cli_errors(jo):
                out = fn(**b.arguments)
            if out is not None and (jo or always_json):
                emit_json(out)

        wrapper.__signature__ = new_sig  # type: ignore[attr-defined]
        wrapper.__annotations__ = {
            **{k: v for k, v in res.items() if k != "kw"},
            **{k: merged[k][0] for k in opts},
        }
        return group.command(name)(wrapper)

    return decorator

def dump(obj: Any) -> Any:
    return obj.model_dump(mode="json") if hasattr(obj, "model_dump") else obj

def client_from(kw: dict[str, Any]) -> CMIPClient:
    return CMIPClient(
        node=kw.get("node", "auto"), proxy=kw.get("proxy"),
        mirrors=kw.get("mirror"), local_roots=kw.get("local_root"),
    )

def fmt_size(num: int | None) -> str:
    if num is None:
        return "?"
    val = float(num)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or u == "TB":
            return f"{int(val)} B" if u == "B" else f"{val:.2f} {u}"
        val /= 1024
    return f"{num} B"

def emit_json(payload: Any) -> None:
    typer.echo(json.dumps(dump(payload), indent=2, ensure_ascii=False))

def emit_error(msg: str, *, json_out: bool, code: int = 1) -> NoReturn:
    emit_json({"status": "error", "error": msg}) if json_out else err_console.print(
        f"[red]{esc(msg)}[/red]"
    )
    raise typer.Exit(code)

@contextmanager
def cli_errors(json_out: bool, *, code: int = 1, prefix: str = "") -> Iterator[None]:
    try:
        yield
    except typer.Exit:
        raise
    except _ERRS as exc:
        emit_error(f"{prefix}{exc}", json_out=json_out, code=code)

def write_new(path: Path, text: str) -> None:
    with path.open("x", encoding="utf8") as fh:
        fh.write(text)

def table(title: str, cols: Sequence[str | tuple[str, str]], rows: Iterable[Sequence[str]]) -> None:
    tbl = Table(title=title)
    for col in cols:
        tbl.add_column(col[0], justify=col[1]) if isinstance(col, tuple) else tbl.add_column(col)
    for row in rows:
        tbl.add_row(*row)
    console.print(tbl)

def dl_status(dl: int, skip: int, fail: int) -> str:
    return "completed" if not fail else ("failed" if not (dl or skip) else "completed_with_errors")

def build_query(kw: dict[str, Any], *, default_limit: int = 50, json_out: bool = False) -> m.Query:
    bools = ("one_member", "probe_missing", "with_cell_measures", "solr_search")
    data: dict[str, Any] = {
        "project": kw["project"], "years": kw.get("years"),
        "require_complete": kw.get("complete", False), "limit": kw.get("limit", default_limit),
        **{k: kw.get(k, False) for k in bools},
        **{q_k: kw.get(c_k) or [] for c_k, q_k in _QMAP.items()},
    }
    with cli_errors(json_out, code=2, prefix="Invalid query: "):
        q = m.Query(**data)
    if req := kw.get("requirements"):
        from cmipget.discovery.requirements import read_requirements
        q.requirements = read_requirements(req)
    return q

def print_hints(hints: list[Any], warnings: list[Any], notices: list[str] | None = None) -> None:
    for w in warnings:
        v = esc(", ".join(w.top_values[:4]))
        console.print(
            f"[yellow]Ambiguity ({esc(str(w.field))}):[/yellow] {w.distinct_count} values "
            f"({v}). {esc(str(w.suggestion))}"
        )
    for h in hints:
        sg = esc(f" -> try {h.suggested_values}") if h.suggested_values else ""
        hdr = f"{esc(str(h.field))}={esc(str(h.value))}"
        console.print(f"[cyan]Hint ({hdr}):[/cyan] {esc(str(h.message))}{sg}")
    for note in notices or []:
        console.print(f"[magenta]Notice:[/magenta] {esc(note)}")

@app.callback(invoke_without_command=True)
def _root_callback(
    version: Annotated[bool, typer.Option("--version", "-V", help="Show version.")] = False,
) -> None:
    if version:
        typer.echo(__version__)
        raise typer.Exit(0)
