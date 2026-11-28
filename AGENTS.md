# AGENTS.md — Instructions for AI Agents

This repository provides **cmipget** (`cmip7` & `cmip6` ESGF-NG STAC downloader) and its Agent Skill **cmipget-agent**.

## If a user asks you to download CMIP7 / CMIP6 data

1. Read [skills/cmipget-agent/SKILL.md](skills/cmipget-agent/SKILL.md) and follow its 5-step workflow. Full integration details live in [docs/agent-guide.md](docs/agent-guide.md) (and [docs/prompts.md](docs/prompts.md) for user-facing prompt templates).
2. Prefer **MCP tools** if configured (`cmipget mcp`, 12 tools including `search_cloud_mirrors`; for cloud Zarr NetCDF export run CLI `cmipget cloud download`), or run **CLI with `--json`** (`uvx cmipget ... --json` or `pip install cmipget` -> `cmipget ... --json`).
3. Always inspect `plan --json` (`bytes_to_download`, `disk_ok`, `exceeds_limit`, `warnings`, `notices`, `hints`) before downloading, respect `confirmation_required` / `insufficient_disk_space` statuses, confirm large batches (`>10 GB`) or ambiguous variants with the user, use `start_download_job` / `--background` for multi-GB transfers, and run `verify --json` after download.

## If you are developing this repository

- Keep code changes minimal, direct, and well-tested (`ruff check src tests` and `pytest -m "not live"`).
- Avoid speculative abstractions or unrequested options.
