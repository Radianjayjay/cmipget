from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Annotated, Literal

import httpx
import typer
from rich.table import Table

from cmipget.cli.common import _emit_error, _emit_json, app, console, err_console
from cmipget.client import CMIPClient
from cmipget.models import (
    Layout,
    NodeName,
    SingleProject,
)
from cmipget.output.report import render_report
from cmipget.output.report import report as acquisition_report
from cmipget.validation.diagnostics import doctor as diagnose_environment
from cmipget.validation.reconcile import reconcile
from cmipget.validation.science import scientific_audit
from cmipget.web.reports import render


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
    if json_out:
        _emit_json(result)
    else:
        typer.echo(
            f"Reconciliation {result['status']} · "
            f"{result['verified']}/{result['expected']} verified"
        )
        for label in ("missing", "extra"):
            for filename in result[label]:
                typer.echo(f"{label}: {filename}")
        if result["science"]:
            typer.echo(f"Scientific audit: {result['science']['status']}")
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


@app.command()
def doctor(
    path: Annotated[Path, typer.Argument()] = Path("."),
    plan_id: Annotated[str | None, typer.Option("--plan-id")] = None,
    offline: Annotated[bool, typer.Option("--offline")] = False,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Check storage, Python, catalogue connectivity and optional plan replicas."""
    try:
        result = asyncio.run(diagnose_environment(path, plan_id, offline))
        if json_out:
            _emit_json(result)
        else:
            typer.echo(f"cmipget {result['version']} · {result['status']} · {result['output_dir']}")
            for field, value in result.items():
                if field not in ("version", "status", "output_dir", "checks"):
                    typer.echo(f"{field}: {value}")
            for check in result["checks"]:
                outcome = "ok" if check["ok"] else check.get("error") or "failed"
                typer.echo(f"{check['kind']} {check['host']}: {outcome}")
    except (ValueError, OSError, httpx.HTTPError) as exc:
        _emit_error(str(exc), json_out=json_out)


@app.command()
def report(
    path: Path,
    plan_id: Annotated[str | None, typer.Option("--plan-id")] = None,
    fmt: Annotated[
        Literal["markdown", "html", "json", "csv"], typer.Option("--format")
    ] = "markdown",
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
