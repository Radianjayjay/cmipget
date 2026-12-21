from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Annotated, Literal

import typer

from cmipget import operations
from cmipget.cli.common import _emit_error, _emit_json, app, console, mcp_app, skill_app
from cmipget.jobs.recovery import diagnose
from cmipget.skill_helper import SkillTarget, install_skill, render_mcp_config, show_skill
from cmipget.web.reports import render
from cmipget.web.server import serve


@mcp_app.callback(invoke_without_command=True)
def mcp_default(ctx: typer.Context) -> None:
    """Start the cmipget stdio MCP server (default when no subcommand is given)."""
    if ctx.invoked_subcommand is None:
        from cmipget.mcp_server import run_mcp_server

        run_mcp_server()


@mcp_app.command("config")
def mcp_config(
    command: Annotated[str, typer.Option("--command", help="uvx, cmipget, or python")] = "uvx",
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Print ready-to-paste MCP client configuration JSON."""
    config = render_mcp_config(command=command)
    if json_out:
        typer.echo(json.dumps(config, ensure_ascii=False, separators=(",", ":")))
    else:
        _emit_json(config)


@skill_app.command("show")
def skill_show(json_out: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Print the bundled cmipget-agent SKILL.md."""
    try:
        content = show_skill()
    except (FileNotFoundError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json({"skill": "cmipget-agent", "content": content})
    else:
        sys.stdout.write(content)


@skill_app.command("install")
def skill_install(
    target: Annotated[SkillTarget, typer.Option("--target")] = "agents",
    dest_dir: Annotated[Path | None, typer.Option("--dir")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Install cmipget-agent skill into a local agent skills directory."""
    try:
        installed = install_skill(target=target, dest_dir=dest_dir)
    except (ValueError, FileNotFoundError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
    if json_out:
        _emit_json({"target": target, "installed_path": str(installed)})
    else:
        console.print(f"Installed cmipget-agent skill to {installed}")


@app.command()
def dashboard(
    path: Annotated[Path | None, typer.Argument()] = None,
    port: Annotated[int, typer.Option("--port", min=1, max=65535)] = 8765,
    html_out: Annotated[Path | None, typer.Option("--html")] = None,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Monitor transfers on loopback, or export a snapshot without starting a server."""
    try:
        if not html_out and not json_out:
            serve(path, port)
            return
        data = diagnose(path or Path("./cmip_data"))
        if html_out:
            with html_out.open("x", encoding="utf8") as out:
                out.write(render(data))
        if json_out:
            _emit_json(data)
    except (OSError, ValueError, sqlite3.Error) as exc:
        _emit_error(str(exc), json_out=json_out)


@app.command("config")
def config_cmd(
    action: Literal["export", "import"],
    path: Path,
    json_out: Annotated[bool, typer.Option("--json")] = False,
):
    """Import or export portable defaults for cmipget run."""
    try:
        _emit_json(operations.transfer_settings(action, path))
    except (ValueError, OSError) as exc:
        _emit_error(str(exc), json_out=json_out)
