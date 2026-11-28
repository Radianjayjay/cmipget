# AGENTS.md — Instructions for AI Agents

This repository provides **cmipget** (`cmip7` & `cmip6` ESGF-NG STAC downloader) and its Agent Skill **cmipget-agent**.

## If a user asks you to download CMIP7 / CMIP6 data

1. Read [skills/cmipget-agent/SKILL.md](skills/cmipget-agent/SKILL.md) and follow its 5-step workflow.
2. Prefer **MCP tools** if configured (`cmipget mcp`), or run **CLI with `--json`** (`uvx cmipget ... --json` or `pip install cmipget` -> `cmipget ... --json`).
3. Always inspect `plan --json` (`bytes_to_download`, `warnings`, `hints`) before downloading, confirm large batches (`>10 GB`) or ambiguous variants with the user, and run `verify --json` after download.

## If you are developing this repository

- Keep code changes minimal, direct, and well-tested (`ruff check src tests` and `pytest -m "not live"`).
- Avoid speculative abstractions or unrequested options.
