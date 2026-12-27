# AGENTS.md

This repository contains `cmipget`, an ESGF-NG STAC downloader for CMIP7 and CMIP6, and its bundled skill `cmipget-agent`.

## Downloading CMIP7 or CMIP6 data for a user

1. Follow the 5-step workflow in [skills/cmipget-agent/SKILL.md](skills/cmipget-agent/SKILL.md). Integration details are in [docs/agents/agent-guide.md](docs/agents/agent-guide.md), and copy-paste user prompts are in [docs/agents/prompts.md](docs/agents/prompts.md).
2. Prefer MCP tools when configured (`cmipget mcp`, 24 tools including `search_cloud_mirrors`, `manage_catalog`, `prune_jobs`, `adopt_local_files`, `generate_citations`, and `reproduce_lockfile`; for cloud Zarr NetCDF export run CLI `cmipget cloud download`). Otherwise run the CLI with `--json` (`uvx cmipget ... --json` or `cmipget ... --json`).
3. Always inspect `plan --json` (`bytes_to_download`, `disk_ok`, `exceeds_limit`, `warnings`, `notices`, `hints`) before starting a download, respect `confirmation_required` and `insufficient_disk_space`, ask the user before downloading over 10 GB or resolving ambiguous variants, use `start_download_job` or `--background` for multi-GB transfers, respect active HTTP 429 cooldowns (`retry_at`), and run `verify --json` afterward.

## Developing this repository

- Keep changes minimal, direct, and tested (`ruff check src tests` and `pytest -m "not live"`).
- Avoid speculative abstractions or unrequested options.
