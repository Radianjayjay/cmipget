from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape as esc
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TransferSpeedColumn

from cmipget import operations
from cmipget.cli import common as c
from cmipget.client import CMIPClient
from cmipget.jobs.recovery import repair_plan
from cmipget.models import DownloadConfig, DownloadPlan, ExportFormat
from cmipget.planning.approval import transfer_blocker

_DL_EXTRA: dict[str, tuple[Any, Any]] = {
    "yes": c.opt(bool, False, "-y", "--yes", help="Bypass --max-gb limit."),
    "concurrency": c.opt(int, 4, "--concurrency"),
    "segmented": c.opt(bool | None, None, "--segmented/--no-segmented", help="Defaults on for bg."),
    "segments": c.opt(int, 4, "--segments"),
    "segment_min_mb": c.opt(int, 32, "--segment-min-mb", min=1),
    "solr_fallback": c.opt(bool, True, "--solr-fallback/--no-solr-fallback"),
    "rate_limit_kib": c.opt(int, 0, "--rate-limit-kib", min=0),
    "recovery_rounds": c.opt(int | None, None, "--recovery-rounds", min=0, max=12),
    "verify": c.opt(bool, True, "--verify/--no-verify"),
}
_DL_OPTS = (
    "output",
    *c.PLAN_OPTS,
    "max_gb",
    "dry_run",
    "background",
    "check_netcdf",
    "validate_cmd",
    *_DL_EXTRA,
)
_REP_OPTS = ("validate_cmd", "dry_run", "yes", "background", "check_netcdf", "json_out")
_PROG_COLS = (
    TextColumn("[progress.description]{task.description}"),
    BarColumn(),
    DownloadColumn(),
    TransferSpeedColumn(),
)


def _execute(
    client: CMIPClient,
    p: DownloadPlan,
    cfg: DownloadConfig,
    *,
    jo: bool,
    dry_run: bool,
    bg: bool,
    rich_ui: bool = True,
) -> None:
    status = "dry_run" if dry_run else None
    if not status:
        with c.cli_errors(jo, code=2 if rich_ui else 1):
            status = transfer_blocker(p)
    if status:
        if jo or not rich_ui:
            c.emit_json({"status": status, "plan": c.dump(p)})
        elif status == "dry_run":
            sz = c.fmt_size(p.bytes_to_download)
            c.console.print(f"Dry run: {p.files_to_download} files ({sz})")
            c.print_hints(p.hints, p.warnings, p.notices)
        else:
            msg = (
                "Insufficient free disk space for planned download."
                if status == "insufficient_disk_space"
                else f"{p.confirmation_reason()} Confirm before re-running with --yes."
            )
            c.err_console.print(f"[red]{msg}[/red]")
        if status != "dry_run":
            raise typer.Exit(2)
        return
    if bg:
        job = client.start_job(p, cfg)
        if jo or not rich_ui:
            return c.emit_json({"status": "started", "job": c.dump(job)})
        return c.console.print(f"Started background job [bold]{job.job_id}[/bold] (pid={job.pid})")
    if not rich_ui or jo:
        rep = client.download_sync(p, cfg)
        c.emit_json(
            rep
            if not rich_ui
            else {
                "status": c.dl_status(rep.downloaded, rep.skipped, rep.failed),
                "notices": p.notices,
                "report": c.dump(rep),
            }
        )
    else:
        c.print_hints(p.hints, p.warnings, p.notices)
        with Progress(*_PROG_COLS, console=c.console) as prog:
            tid = prog.add_task("Downloading", total=max(p.total_bytes, 1))
            rep = client.download_sync(
                p,
                cfg,
                on_progress=lambda _c, _t, db, tb, cur: prog.update(
                    tid,
                    total=max(tb, 1),
                    completed=db,
                    description=esc(cur) if cur else "Downloading",
                ),
            )
        c.console.print(
            f"Done: [green]{rep.downloaded} downloaded[/green], {rep.skipped} skipped, "
            f"[red]{rep.failed} failed[/red]. Manifest: {rep.manifest_path}"
        )
    if rep.failed > 0:
        raise typer.Exit(1)


@c.cmd(c.app, opts=_DL_OPTS, overrides=_DL_EXTRA)
def download(**kw: Any) -> None:
    """Download CMIP7/CMIP6 files with resume, optional multi-segment Range, and SHA-256."""
    jo, bg, rr = kw["json_out"], kw["background"], kw["recovery_rounds"]
    q = c.build_query(kw, json_out=jo)
    with c.cli_errors(jo, code=2, prefix="Invalid download config: "):
        cfg = DownloadConfig(
            node=kw["node"],
            concurrency=kw["concurrency"],
            rate_limit_kib=kw["rate_limit_kib"],
            proxy=kw["proxy"],
            verify_checksum=kw["verify"],
            recovery_rounds=(5 if bg else 0) if rr is None else rr,
            segmented=bg if kw["segmented"] is None else kw["segmented"],
            segment_count=kw["segments"],
            segment_min_bytes=kw["segment_min_mb"] * 1024 * 1024,
            solr_fallback=kw["solr_fallback"],
            validate_netcdf=kw["check_netcdf"],
            validate_cmd=kw["validate_cmd"],
        )
    client = c.client_from(kw)
    p = client.plan_sync(
        q,
        output_dir=kw["output"],
        layout=kw["layout"],
        max_total_gb=None if kw["yes"] else kw["max_gb"],
        verify_existing=kw["verify"],
    )
    _execute(client, p, cfg, jo=jo, dry_run=kw["dry_run"], bg=bg)


@c.cmd(c.app, "export", opts=("output", *c.PLAN_OPTS))
def export_cmd(
    fmt: Annotated[ExportFormat, typer.Option("--format")] = "urls",
    out_file: Annotated[Path | None, typer.Option("--out-file")] = None,
    batch_size: Annotated[int | None, typer.Option("--batch-size", min=1)] = None,
    **kw: Any,
) -> Any:
    """Export CSV, IDM text batches, URLs, aria2c, wget, Globus, OPeNDAP or Kerchunk."""
    q, client = c.build_query(kw, json_out=kw["json_out"]), c.client_from(kw)
    p = client.plan_sync(q, output_dir=kw["output"], layout=kw["layout"])
    content = client.export(p, fmt=fmt, output_path=out_file, batch_size=batch_size)
    is_batch = bool(batch_size or (fmt == "idm" and out_file))
    if kw["json_out"]:
        return {
            "format": fmt,
            "out_file": str(out_file) if out_file else None,
            "batch_files": content.splitlines() if is_batch else [],
            "content": content,
        }
    if out_file is None:
        sys.stdout.write(content)
    else:
        c.console.print(
            content if batch_size or fmt == "idm" else f"Exported {fmt} to {out_file}", markup=False
        )


@c.cmd(c.app, opts=_REP_OPTS)
def repair(
    path: Path,
    recovery_rounds: Annotated[int, typer.Option("--recovery-rounds", min=0, max=12)] = 5,
    **kw: Any,
) -> None:
    """Reconcile a saved queue with disk and resume missing or damaged files."""
    dry_run, bg = kw["dry_run"], kw["background"]
    p = repair_plan(path, None if kw["yes"] else 10, defer_checks=bg or dry_run)
    cfg = DownloadConfig(
        segmented=True,
        recovery_rounds=recovery_rounds,
        validate_netcdf=kw["check_netcdf"],
        validate_cmd=kw["validate_cmd"],
    )
    _execute(CMIPClient(), p, cfg, jo=kw["json_out"], dry_run=dry_run, bg=bg, rich_ui=False)


@c.cmd(c.app, opts=("json_out",), always_json=True)
def run(plan_id: str, config: Annotated[Path | None, typer.Option("--config")] = None, **_: Any):
    """Start the approved plan in the background without new discovery."""
    return dict(
        status="started", job=c.dump(operations.run_saved(plan_id, operations.settings(config)))
    )
