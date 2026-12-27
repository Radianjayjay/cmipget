from __future__ import annotations

from typing import Annotated, Any

import typer

from cmipget.cli import common as c
from cmipget.client import CMIPClient
from cmipget.jobs import manager as jobs_mgr


def _control(job_id: str, action: str, plan_sha256: str | None):
    digest = (
        plan_sha256 if plan_sha256 is not None
        else jobs_mgr.get_job(job_id).authorization.get("plan_sha256")
    )
    return jobs_mgr.control(job_id, action, digest=digest)

@c.cmd(c.jobs_app, "list", opts=("json_out",))
def jobs_list(**kw: Any) -> Any:
    """List background download jobs."""
    items = CMIPClient().list_jobs()
    if kw["json_out"]:
        return [c.dump(j) for j in items]
    c.table(
        "Background Jobs", ("Job ID", "Status", "Files", "Output Dir"),
        [(j.job_id, j.status, f"{j.completed_files}/{j.total_files}", j.output_dir) for j in items],
    )

@c.cmd(c.jobs_app, "status", opts=("json_out",))
def jobs_status(job_id: Annotated[str, typer.Argument()], **kw: Any) -> Any:
    """Show status of a background download job."""
    j = CMIPClient().get_job(job_id)
    return j if kw["json_out"] else c.console.print(
        f"{j.job_id}: {j.status} ({j.completed_files}/{j.total_files})"
    )

@c.cmd(c.jobs_app, "cancel", opts=("json_out",))
def jobs_cancel(
    job_id: Annotated[str, typer.Argument()],
    plan_sha256: Annotated[str | None, typer.Option("--plan-sha256")] = None, **kw: Any,
) -> Any:
    """Cancel a background download job."""
    j = _control(job_id, "cancel", plan_sha256)
    return j if kw["json_out"] else c.console.print(f"Cancelled {j.job_id} ({j.status})")

@c.jobs_app.command("pause")
@c.jobs_app.command("resume")
@c.jobs_app.command("retry")
def manage_lifecycle(
    ctx: typer.Context,
    job_id: str,
    plan_sha256: Annotated[str | None, typer.Option("--plan-sha256")] = None,
    json_out: c.JsonOpt = False,
) -> None:
    """Request pause, resume, or retry for a job."""
    with c.cli_errors(json_out):
        j = _control(job_id, str(ctx.info_name), plan_sha256)
    c.emit_json(j) if json_out else typer.echo(f"{j.job_id} · {j.status} · priority {j.priority}")


@c.jobs_app.command("priority")
def manage_priority(
    job_id: str,
    level: Annotated[str | None, typer.Argument()] = None,
    plan_sha256: Annotated[str | None, typer.Option("--plan-sha256")] = None,
    json_out: c.JsonOpt = False,
) -> None:
    """Change the priority (low, normal, high) of a job."""
    with c.cli_errors(json_out):
        if level not in ("low", "normal", "high"):
            raise ValueError("Expected priority: low, normal or high")
        j = _control(job_id, level, plan_sha256)
    c.emit_json(j) if json_out else typer.echo(f"{j.job_id} · {j.status} · priority {j.priority}")

@c.cmd(c.jobs_app, "prune", opts=("dry_run", "json_out"))
def jobs_prune(
    older_than_days: Annotated[float, typer.Option("--older-than-days", min=0.0)] = 14.0,
    clean_orphans: Annotated[bool, typer.Option(
        "--clean-orphans", help="Include old completed queues whose output folder is gone."
    )] = False,
    **kw: Any,
) -> Any:
    """Remove old finished job folders."""
    res = jobs_mgr.prune_jobs(
        older_than_days=older_than_days, clean_orphans=clean_orphans, dry_run=kw["dry_run"]
    )
    if kw["json_out"]:
        return res
    verb = "Would remove" if kw["dry_run"] else "Removed"
    c.console.print(
        f"{verb} {res['removed_jobs']} job(s), {res['removed_transfers']} transfer(s) "
        f"({c.fmt_size(res['freed_bytes'])})"
    )
    for warning in res["warnings"]:
        typer.echo(warning, err=True)
