from __future__ import annotations

from typing import Annotated, Literal

import typer
from rich.table import Table

from cmipget.cli.common import _emit_error, _emit_json, console, jobs_app
from cmipget.client import CMIPClient
from cmipget.jobs.manager import control, get_job


def _control(job_id: str, action: str, plan_sha256: str | None):
    digest = (
        plan_sha256 if plan_sha256 is not None else get_job(job_id).authorization.get("plan_sha256")
    )
    return control(job_id, action, digest=digest)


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
    plan_sha256: Annotated[str | None, typer.Option("--plan-sha256")] = None,
) -> None:
    """Cancel a background download job."""
    try:
        j = _control(job_id, "cancel", plan_sha256)
    except (FileNotFoundError, ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json(j)
    else:
        console.print(f"Cancelled {j.job_id} ({j.status})")


@jobs_app.command("pause")
@jobs_app.command("resume")
@jobs_app.command("retry")
@jobs_app.command("priority")
def manage(
    ctx: typer.Context,
    job_id: str,
    plan_sha256: Annotated[str | None, typer.Option("--plan-sha256")] = None,
    level: Annotated[Literal["low", "normal", "high"] | None, typer.Argument()] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Request pause, resume, retry, or change the priority of a job."""
    try:
        if (ctx.info_name == "priority") != bool(level):
            raise ValueError("Only priority takes a level (low, normal or high)")
        job = _control(job_id, level or str(ctx.info_name), plan_sha256)
        if json_out:
            _emit_json(job)
        else:
            typer.echo(f"{job.job_id} · {job.status} · priority {job.priority}")
    except (ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
