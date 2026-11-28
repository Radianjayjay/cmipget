from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any, Literal

SkillTarget = Literal["agents", "claude", "codex", "cursor", "antigravity", "custom"]


def _skill_targets() -> dict[str, Path]:
    home = Path.home()
    return {
        "agents": home / ".agents" / "skills" / "cmipget-agent",
        "claude": home / ".claude" / "skills" / "cmipget-agent",
        "codex": home / ".codex" / "skills" / "cmipget-agent",
        "cursor": home / ".cursor" / "skills" / "cmipget-agent",
        "antigravity": home / ".gemini" / "antigravity" / "skills" / "cmipget-agent",
    }


def skill_source_dir() -> Path:
    """Locate bundled cmipget-agent skill directory (wheel or source checkout)."""
    pkg_skill = Path(__file__).resolve().parent / "_skill"
    if (pkg_skill / "SKILL.md").is_file():
        return pkg_skill
    repo_skill = Path(__file__).resolve().parents[2] / "skills" / "cmipget-agent"
    if (repo_skill / "SKILL.md").is_file():
        return repo_skill
    raise FileNotFoundError("Bundled cmipget-agent SKILL.md could not be located.")


def show_skill() -> str:
    return (skill_source_dir() / "SKILL.md").read_text(encoding="utf-8")


def install_skill(
    target: SkillTarget = "agents",
    dest_dir: str | Path | None = None,
) -> Path:
    src = skill_source_dir()
    targets = _skill_targets()
    if target == "custom":
        if not dest_dir:
            raise ValueError("dest_dir is required when target='custom'.")
        base = Path(dest_dir).expanduser().resolve()
        dst = base if base.name == "cmipget-agent" else base / "cmipget-agent"
    elif dest_dir:
        base = Path(dest_dir).expanduser().resolve()
        dst = base if base.name == "cmipget-agent" else base / "cmipget-agent"
    elif target in targets:
        dst = targets[target]
    else:
        raise ValueError(f"Unknown skill target: {target!r}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, dirs_exist_ok=True)
    return dst


def render_mcp_config(command: str = "uvx") -> dict[str, Any]:
    """Return MCP client config JSON snippet for cmipget."""
    if command == "uvx":
        entry = {"command": "uvx", "args": ["cmipget", "mcp"]}
    elif command == "python":
        entry = {"command": sys.executable, "args": ["-m", "cmipget.mcp_server"]}
    else:
        entry = {"command": command, "args": ["mcp"]}
    return {"mcpServers": {"cmipget": entry}}
