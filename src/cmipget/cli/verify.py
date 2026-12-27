from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from cmipget.cli import common as c
from cmipget.client import CMIPClient
from cmipget.models import SingleProject
from cmipget.output.citation import (
    CiteFormat,
    build_citations,
    export_lockfile,
    render_citations,
)
from cmipget.output.report import render_report
from cmipget.output.report import report as acquisition_report
from cmipget.validation.diagnostics import doctor as diagnose_environment
from cmipget.validation.reconcile import reconcile
from cmipget.validation.science import scientific_audit
from cmipget.web.reports import render

_SPROJ6 = c.opt(SingleProject, "cmip6", "-p", "--project")
_FMT = Literal["markdown", "html", "json", "csv"]
_LEVEL = Literal["size", "checksum", "readable", "scientific"]


@c.cmd(c.app, "reconcile", opts=("scientific", "json_out"))
def reconcile_cmd(
    paths: Annotated[list[Path], typer.Argument()],
    plans: Annotated[list[Path], typer.Option("--plan")],
    **kw: Any,
) -> None:
    """Match manifests from multiple directories against one or more frozen plans."""
    res = reconcile(paths, plans, kw["scientific"])
    if kw["json_out"]:
        c.emit_json(res)
    else:
        typer.echo(f"Reconciliation {res['status']} · {res['verified']}/{res['expected']} verified")
        for lbl in ("missing", "extra"):
            for fn in res[lbl]:
                typer.echo(f"{lbl}: {fn}")
        if res["science"]:
            typer.echo(f"Scientific audit: {res['science']['status']}")
    if res["status"] != "ok":
        raise typer.Exit(1)


@c.cmd(c.app, opts=("local_root", "check_netcdf", "validate_cmd", "json_out"))
def verify(
    path: Annotated[Path, typer.Argument(help="Output directory or manifest.json path.")],
    level: Annotated[_LEVEL, typer.Option("--level")] = "checksum",
    **kw: Any,
) -> None:
    """Verify downloaded files against manifest.json."""
    rep = CMIPClient(local_roots=kw["local_root"]).verify(
        path,
        validate_netcdf=kw["check_netcdf"] or level == "readable",
        validate_cmd=kw["validate_cmd"],
        size_only=level == "size",
    )
    if level == "scientific":
        aud = scientific_audit(path, local_roots=kw["local_root"])
        if kw["json_out"]:
            c.emit_json(dict(verification=c.dump(rep), science=aud))
        else:
            c.console.print(
                f"SHA-256 verified {rep.ok}/{rep.total} ({rep.failed} failed, "
                f"{rep.no_checksum} unchecked) · Scientific audit: {aud['status']}"
            )
        if rep.failed or aud["status"] != "ok":
            raise typer.Exit(1)
        return
    if kw["json_out"]:
        c.emit_json(rep)
    else:
        passed, lbl = (rep.size_ok, "Size") if level == "size" else (rep.ok, "SHA-256")
        c.console.print(
            f"{lbl} verified {passed}/{rep.total} "
            f"({rep.failed} failed, {rep.no_checksum} unchecked)"
        )
        if rep.checks_pending:
            c.err_console.print(f"Readability unavailable for {rep.checks_pending} files")
    if rep.failed > 0 or (level == "readable" and rep.checks_pending):
        raise typer.Exit(1)


@c.cmd(c.app, opts=("project", "layout", "json_out"), overrides={"project": _SPROJ6})
def adopt(
    output: Annotated[Path, typer.Argument()] = Path("./cmip_data"),
    urls_file: Annotated[Path | None, typer.Option("--urls-file")] = None,
    checksums: Annotated[bool, typer.Option("--checksums")] = False,
    **kw: Any,
) -> Any:
    """Adopt an existing CMIP directory and/or urls.txt/aria2c file into manifest.json."""
    p = CMIPClient().adopt(
        output,
        urls_file=urls_file,
        project=kw["project"],
        layout=kw["layout"],
        compute_checksums=checksums,
    )
    if kw["json_out"]:
        return p
    c.console.print(
        f"Adopted {p.output_dir}: {p.files_skipped} existing, {p.files_to_download} remaining"
    )


@c.cmd(c.app, opts=("scientific", "html_out", "local_root", "node", "proxy", "json_out"))
def audit(
    path: Annotated[Path, typer.Argument(help="Output directory or manifest.json path.")],
    **kw: Any,
) -> Any:
    """Audit manifest.json against STAC with CMIP6 Solr version fallback."""
    html_out = kw["html_out"]
    if kw["scientific"]:
        res = scientific_audit(path, local_roots=kw["local_root"])
        if html_out and "coverage" in res:
            c.write_new(html_out, render(res))
        c.emit_json(res)
        if res["status"] != "ok":
            raise typer.Exit(1)
        return None
    if html_out:
        raise ValueError("--html requires --scientific")
    rep = c.client_from(kw).audit_sync(path)
    if kw["json_out"]:
        return rep
    rows = [
        (r.filename, r.status, r.source or "-", r.latest_dataset_id or r.message or "-")
        for r in rep.results
    ]
    c.table(
        f"Manifest Audit ({rep.total} files)", ("File", "Status", "Source", "Latest / Note"), rows
    )
    cm = f", cloud_mirror={rep.cloud_mirror}" if rep.cloud_mirror else ""
    c.console.print(
        f"Summary: current={rep.current}, superseded={rep.superseded}, "
        f"retracted={rep.retracted}, unindexed={rep.unindexed}{cm}, errors={rep.errors}"
    )


@c.cmd(c.app, opts=("plan_id", "proxy", "json_out"))
def doctor(
    path: Annotated[Path, typer.Argument()] = Path("."),
    offline: Annotated[bool, typer.Option("--offline")] = False,
    **kw: Any,
) -> Any:
    """Check storage, Python, catalogue connectivity and optional plan replicas."""
    res = asyncio.run(diagnose_environment(path, kw["plan_id"], offline, proxy=kw["proxy"]))
    if kw["json_out"]:
        return res
    typer.echo(f"cmipget {res['version']} · {res['status']} · {res['output_dir']}")
    for k, v in res.items():
        if k not in ("version", "status", "output_dir", "checks"):
            typer.echo(f"{k}: {v}")
    for ck in res["checks"]:
        out = "ok" if ck["ok"] else ck.get("error") or "failed"
        typer.echo(f"{ck['kind']} {ck['host']}: {out}")


@c.cmd(c.app, opts=("plan_id", "json_out"))
def report(
    path: Path,
    fmt: Annotated[_FMT, typer.Option("--format")] = "markdown",
    out: Annotated[Path | None, typer.Option("-o", "--output")] = None,
    **kw: Any,
) -> Any:
    """Recheck file contents and generate a provenance report."""
    data = acquisition_report(path, kw["plan_id"])
    if out:
        c.write_new(out, render_report(data, fmt))
    if kw["json_out"]:
        return data
    if not out:
        typer.echo(render_report(data, fmt))


@c.cmd(c.app, opts=("json_out",))
def cite(
    path: Annotated[Path, typer.Argument(help="Output directory, manifest.json, or cmipget.lock.")],
    fmt: Annotated[CiteFormat, typer.Option("--format")] = "markdown",
    out: Annotated[Path | None, typer.Option("-o", "--output")] = None,
    lock_out: Annotated[
        Path | None, typer.Option("--lock", help="Also write a deterministic cmipget.lock file.")
    ] = None,
    **kw: Any,
) -> Any:
    """Generate paper-ready dataset & software citations and optional deterministic lockfile."""
    data = build_citations(path)
    rendered = render_citations(data, fmt)
    if out is not None:
        c.write_new(out, rendered)
    if lock_out is not None:
        export_lockfile(path, output_path=lock_out)
    if kw["json_out"]:
        return {**data, "lock_file": str(lock_out) if lock_out else None}
    if out is None:
        typer.echo(rendered)


@c.cmd(
    c.app,
    opts=("output", "layout", "max_gb", "mirror", "local_root", "node", "proxy", "json_out"),
)
def reproduce(
    lockfile: Annotated[Path, typer.Argument(help="Path to cmipget.lock file.")],
    allow_retracted: Annotated[
        bool, typer.Option("--allow-retracted", help="Include retracted locked datasets.")
    ] = False,
    freeze: Annotated[
        bool, typer.Option("--freeze", help="Freeze the reproduction plan for inspect/approve/run.")
    ] = False,
    **kw: Any,
) -> Any:
    """Build a safe download plan reproducing exact pinned versions from a cmipget.lock."""
    from cmipget import operations

    client = c.client_from(kw)
    plan = client.reproduce_sync(
        lockfile,
        output_dir=kw["output"],
        layout=kw["layout"],
        max_total_gb=kw["max_gb"],
        allow_retracted=allow_retracted,
    )
    from cmipget.planning.approval import transfer_blocker

    plan_id = None
    if freeze and plan.files:
        if transfer_blocker(plan) == "insufficient_disk_space":
            raise ValueError("Insufficient disk space to freeze reproduction plan")
        plan_id = operations.freeze(plan)
    if kw["json_out"]:
        out = c.dump(plan)
        if plan_id:
            out["plan_id"] = plan_id
        return out
    sz = c.fmt_size(plan.bytes_to_download)
    c.console.print(
        f"Reproduction plan: {plan.files_to_download} to download ({sz}), "
        f"{plan.files_skipped} verified locally"
    )
    if plan_id:
        c.console.print(f"Frozen plan ID: [bold]{plan_id}[/bold]")
    c.print_hints(plan.hints, plan.warnings, plan.notices)
