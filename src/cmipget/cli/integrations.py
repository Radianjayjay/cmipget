from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from cmipget import operations
from cmipget.cli import common as c
from cmipget.jobs.recovery import diagnose
from cmipget.skill_helper import SkillTarget, install_skill, render_mcp_config, show_skill
from cmipget.web.reports import render
from cmipget.web.server import serve


@c.mcp_app.callback(invoke_without_command=True)
def mcp_default(ctx: typer.Context) -> None:
    """Start the cmipget stdio MCP server (default when no subcommand is given)."""
    if ctx.invoked_subcommand is None:
        from cmipget.mcp_server import run_mcp_server
        run_mcp_server()

@c.cmd(c.mcp_app, "config", opts=("json_out",))
def mcp_config(
    command: Annotated[str, typer.Option("--command", help="uvx, cmipget, or python")] = "uvx",
    **kw: Any,
) -> None:
    """Print ready-to-paste MCP client configuration JSON."""
    cfg = render_mcp_config(command=command)
    if kw["json_out"]:
        typer.echo(json.dumps(cfg, ensure_ascii=False, separators=(",", ":")))
    else:
        c.emit_json(cfg)

@c.cmd(c.skill_app, "show", opts=("json_out",))
def skill_show(**kw: Any) -> Any:
    """Print the bundled cmipget-agent SKILL.md."""
    content = show_skill()
    return {"skill": "cmipget-agent", "content": content} if kw["json_out"] else sys.stdout.write(
        content
    )

@c.cmd(c.skill_app, "install", opts=("json_out",))
def skill_install(
    target: Annotated[SkillTarget, typer.Option("--target")] = "agents",
    dest_dir: Annotated[Path | None, typer.Option("--dir")] = None, **kw: Any,
) -> Any:
    """Install cmipget-agent skill into a local agent skills directory."""
    inst = install_skill(target=target, dest_dir=dest_dir)
    if kw["json_out"]:
        return {"target": target, "installed_path": str(inst)}
    c.console.print(f"Installed cmipget-agent skill to {inst}")

@c.cmd(c.app, opts=("html_out", "json_out"))
def dashboard(
    path: Annotated[Path | None, typer.Argument()] = None,
    port: Annotated[int, typer.Option("--port", min=1, max=65535)] = 8765, **kw: Any,
) -> Any:
    """Monitor transfers on loopback, or export a snapshot without starting a server."""
    if not kw["html_out"] and not kw["json_out"]:
        return serve(path, port)
    data = diagnose(path or Path("./cmip_data"))
    if kw["html_out"]:
        c.write_new(kw["html_out"], render(data))
    return data if kw["json_out"] else None

@c.cmd(c.app, "config", opts=("json_out",), always_json=True)
def config_cmd(action: Literal["export", "import"], path: Path, **_: Any) -> Any:
    """Import or export portable defaults for cmipget run."""
    return operations.transfer_settings(action, path)
