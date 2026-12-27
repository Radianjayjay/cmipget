from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any, Literal

SkillTarget = Literal["agents", "claude", "codex", "cursor", "antigravity", "custom"]
_TARGETS = {
    "agents": (".agents",), "claude": (".claude",), "codex": (".codex",),
    "cursor": (".cursor",), "antigravity": (".gemini", "antigravity"),
}
def _skill_targets() -> dict[str, Path]:
    return {k: Path.home().joinpath(*p, "skills", "cmipget-agent") for k, p in _TARGETS.items()}
def skill_source_dir() -> Path:
    root = Path(__file__).resolve()
    for cand in (root.parent / "_skill", root.parents[2] / "skills" / "cmipget-agent"):
        if (cand / "SKILL.md").is_file():
            return cand
    raise FileNotFoundError("Bundled cmipget-agent SKILL.md could not be located.")
def show_skill() -> str:
    return (skill_source_dir() / "SKILL.md").read_text(encoding="utf-8")
def install_skill(target: SkillTarget = "agents", dest_dir: str | Path | None = None) -> Path:
    if dest_dir:
        base = Path(dest_dir).expanduser().resolve()
        dst = base if base.name == "cmipget-agent" else base / "cmipget-agent"
    elif target == "custom":
        raise ValueError("dest_dir is required when target='custom'.")
    elif target in (targets := _skill_targets()):
        dst = targets[target]
    else:
        raise ValueError(f"Unknown skill target: {target!r}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(skill_source_dir(), dst, dirs_exist_ok=True)
    return dst
def render_mcp_config(command: str = "uvx") -> dict[str, Any]:
    cmd, args = (
        ("uvx", ["cmipget", "mcp"]) if command == "uvx"
        else (sys.executable, ["-m", "cmipget.mcp_server"]) if command == "python"
        else (command, ["mcp"])
    )
    return {"mcpServers": {"cmipget": {"command": cmd, "args": args}}}
