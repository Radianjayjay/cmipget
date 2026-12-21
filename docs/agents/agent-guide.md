# cmipget AI agent and MCP integration guide

Other guides: [Project README](../../README.md) · [Copy-paste prompts](prompts.md) · [English user guide](../guides/user-guide.md) · [中文 Agent/MCP 指南](agent-guide_zh.md)

## Contents

- [1. Integration modes](#1-integration-modes)
- [2. Client setup (Skill and MCP server)](#2-client-setup-skill-and-mcp-server)
- [3. Recommended 5-step agent workflow](#3-recommended-5-step-agent-workflow)
- [4. MCP tool reference (19 tools)](#4-mcp-tool-reference-19-tools)
- [5. CLI `--json` status values](#5-cli---json-status-values)
- [6. Large batches and timeouts](#6-large-batches-and-timeouts)
- [7. Built-in safety checks](#7-built-in-safety-checks)

## 1. Integration modes

| Mode | Best clients | Notes | Requirement |
|---|---|---|---|
| MCP server (`cmipget mcp`) | Claude Desktop, Claude Code, Cursor, Cherry Studio, Antigravity | Typed schemas and non-blocking `start_download_job` | MCP JSON config (`uvx` supported) |
| Agent skill + CLI `--json` | Claude Code, Codex, Cursor, Antigravity (shell-capable) | Covers all CLI commands, including `cmipget cloud download` | `uvx cmipget` or `pip install cmipget` |
| Direct prompting | Any agent with shell or web read access | Works without installing anything first via [prompts.md](prompts.md) | `uv` or Python >= 3.10 on the host |

## 2. Client setup (Skill and MCP server)

### 2.1 Install the bundled skill (`cmipget-agent`)

The wheel bundles [skills/cmipget-agent/SKILL.md](../../skills/cmipget-agent/SKILL.md). Install it for your client with:

```bash
cmipget skill install --target agents       # ~/.agents/skills/cmipget-agent (default)
cmipget skill install --target claude       # ~/.claude/skills/cmipget-agent
cmipget skill install --target codex        # ~/.codex/skills/cmipget-agent
cmipget skill install --target cursor       # ~/.cursor/skills/cmipget-agent
cmipget skill install --target antigravity  # ~/.gemini/antigravity/skills/cmipget-agent
cmipget skill install --target custom --dir /path/to/skills
```

### 2.2 MCP client configuration

**cmipget** · Run these commands in your virtual environment and copy the generated JSON into the MCP client.

```bash
# Install the published release
python -m pip install "cmipget[science]"
# To install from source, run the following at the repository root instead
# python -m pip install ".[science]"
cmipget mcp config --command python --json
```

List the 19 tools after connecting, or request the built-in `download_cmip_data` prompt with `request` and optional `output_dir`. Fetching the prompt transfers no files.


Zero-install config using `uvx` (also printed by `cmipget mcp config`):

```json
{
  "mcpServers": {
    "cmipget": {
      "command": "uvx",
      "args": ["cmipget", "mcp"]
    }
  }
}
```

Pinned Python interpreter with optional local-pool and cache environment variables (run `cmipget mcp config --command python` to inspect your local path):

```json
{
  "mcpServers": {
    "cmipget": {
      "command": "/path/to/.venv/bin/python",
      "args": ["-m", "cmipget.mcp_server"],
      "env": {
        "CMIPGET_LOCAL_ROOTS": "/public/CMIP7:/public/CMIP6",
        "CMIPGET_CACHE_DIR": "/home/user/.cache/cmipget"
      }
    }
  }
}
```

Claude Code CLI one-liner:

```bash
claude mcp add cmipget -- uvx cmipget mcp
```

## 3. Recommended 5-step agent workflow

| Step | Goal | MCP tool | CLI `--json` | Checks to perform |
|---|---|---|---|---|
| 1. Resolve terms | Translate CN/EN phrases and flag CMIP6 to CMIP7 differences | `resolve_terms` | `cmipget check ... --json` | Keep user flags intact; show `hints` |
| 2. Explore and search | Check live ESGF-NG datasets | `list_facets`, `search_datasets` | `cmipget facets ... --json`, `cmipget search ... --json` | Inspect `warnings`, `notices`, and `total_matched` |
| 3. Plan first | Estimate file count, total GB, disk space, and reused files | `plan_download` | `cmipget plan ... --json` | Inspect `bytes_to_download`, `disk_ok`, `exceeds_limit`, `warnings`, `notices`; ask before large downloads |
| 4. Download | Run foreground or detached background worker | `download_datasets` or `start_download_job` + `get_download_status` | `cmipget download ... --json` (or `--background` + `jobs status`) | Handle `confirmation_required` and `insufficient_disk_space` |
| 5. Verify and audit | Check SHA-256 and online retractions/updates | `verify_local_files`, `audit_local_files` | `cmipget verify <dir> --json`, `cmipget audit <dir> --json` | Report `manifest_path`, `ok`/`no_checksum`/failed counts, `source`, and audit results |

In the final summary to the user, include the output directory, `manifest.json` path, downloaded/skipped/failed counts, SHA-256 verification status (`ok` vs `no_checksum`), any non-STAC `source` notices (`catalog_probe`, `guessed`, `cloud_zarr_*`), and the local file paths.

### Frozen plans and approval

Start status checks with `get_download_status`. Verify an existing manifest directly. Use the full workflow for a new transfer. Pass the following arguments to `plan_download` on the host that owns the target directory.

```json
{
  "project": "cmip6", "source_id": ["ACCESS-CM2"], "experiment_id": ["historical"],
  "table_id": ["Amon"], "variable_id": ["tas"], "one_member": true,
  "output_dir": "./cmip_data", "freeze_plan": true
}
```

1. MCP adds `plan_id` to the flat result. CLI `plan create` nests the plan under `plan`. Review coverage, space, size and ambiguities.
2. After authorization, run `cmipget plan approve PLAN_ID --json` with the same host, account and `CMIPGET_JOBS_DIR`. MCP has no approval tool. Add `--yes` only for explicitly accepted oversize or unknown-size transfers.
3. The CLI command `cmipget run PLAN_ID --json` returns `job.job_id`. Pass `plan_id` to `run_approved_plan` and read top-level `job_id`. Direct `start_download_job` repeats discovery and returns `job.job_id` on success.
4. For controls and cancellation, read `job.authorization.plan_sha256` from `get_download_status`. It is distinct from `plan_id`. Track the new job ID after retry.

## 4. MCP tool reference (19 tools)

Defined in [src/cmipget/mcp/tools.py](../../src/cmipget/mcp/tools.py). List parameters accept both JSON arrays (`["tas", "pr"]`) and comma-separated strings (`"tas,pr"`).

| Tool | Key parameters and defaults | Purpose |
|---|---|---|
| `resolve_terms` | `terms`, `project='cmip7'`, `proxy=None`, `node='auto'` | Resolve CN/EN climate phrases or near matches to facet IDs |
| `list_facets` | `project='cmip7'`, `fields=None`, `source_id`, `experiment_id`, `variable_id`, `frequency`, `realm`, `table_id`, `proxy=None`, `node='auto'` | Live ESGF-NG `/aggregate` facet counts |
| `search_datasets` | `project='cmip7'`, query filters, `years=None`, `one_member=False`, `probe_missing=False`, `require_complete=False`, `with_cell_measures=False`, `limit=50`, `node='auto'` | Search ESGF-NG STAC and return `warnings`, `hints`, and `notices` |
| `search_cloud_mirrors` | `provider='all'`, `project='cmip6'`, filters, `one_member=False`, `limit=50`, `refresh=False`, `proxy=None` | Search Pangeo GCS/AWS CMIP6 cloud Zarr stores (materializing NetCDF4 files uses CLI `cmipget cloud download` or the Python SDK) |
| `plan_download` | `requirements=None`, `freeze_plan=False`, `output_dir='./cmip_data'`, query filters, `layout='compact'`, `max_total_gb=10.0`, `mirrors=None`, `local_roots=None`, `proxy=None`, `node='auto'` | Compute `DownloadPlan` with disk check, local pool reuse, and `exceeds_limit` |
| `download_datasets` | Plan filters except `freeze_plan` + `confirm_large=False`, `concurrency=4`, `segmented=False`, `segment_count=4`, `verify_checksum=True`, `solr_fallback=True` | Run foreground download; returns `confirmation_required` with `plan` if > `max_total_gb` without `confirm_large=True` |
| `start_download_job` | As above with `segmented=True` and five recovery rounds | Launch detached background worker and return `status="started"` with `job_id` |
| `get_download_status` | `job_id=None` | Return one job and its `report`, or all jobs if omitted |
| `cancel_download_job` | `job_id`, `plan_sha256=None` | Supply the current digest for jobs with recorded authorization. A mismatch returns `review_authorization` without cancellation. |
| `verify_local_files` | `path`, `local_roots=None`, `validate_netcdf=False`, `plans=None`, `additional_paths=None`, `scientific=False` | Offline size and SHA-256 check against `manifest.json` |
| `diagnose_download` | `path` | Inspect the queue, active ranges, retry times and rates |
| `repair_download` | `path`, `dry_run=True`, `confirm_large=False`, `validate_netcdf=False` | Check disk against the queue. Inspect the plan and obtain any required confirmation before passing `dry_run=False` to start a background repair |
| `audit_scientific_data` | `path` | Check local coordinates, calendars, continuity and model coverage with `cmipget[science]` |
| `audit_local_files` | `path`, `proxy=None`, `node='auto'` | Online check for `retracted` or `superseded` datasets |
| `check_environment` | `path='.'`, `plan_id=None`, `offline=False` | Diagnose storage and endpoints |
| `run_approved_plan` | `plan_id` | Run a plan approved via CLI |
| `control_download_job` | `job_id`, `plan_sha256`, `action` | Pause, resume, retry or set priority |
| `acquisition_report` | `path`, `plan_id=None` | Check integrity, scientific metadata and provenance |
| `export_download_list` | `output_dir='./cmip_data'`, `fmt='urls'`, `output_file=None`, `batch_size`, `solr_search=False`, `requirements`, plan filters | Generate `csv`, `idm`, `urls`, `aria2c`, `wget`, `globus`, `opendap`, or `kerchunk` output |

## 5. CLI `--json` status values

| `status` value | Commands | Expected agent behavior |
|---|---|---|
| `completed` | `download`, `cloud download` | All files finished (`failed == 0`); proceed to `verify --json` |
| `partial` | `download`, `cloud download` | Some files failed (`failed > 0`); report failed filenames/errors and offer a retry |
| `failed` | `download`, `cloud download` | Zero files succeeded; report the first file error and `notices`, never claim completion |
| `confirmation_required` | `download`, `cloud download` | Batch exceeds `max_total_gb` (default `10.0` GB) or `max_stores` (`5`); stop, show exact numbers to the user, and wait for approval before passing `--yes` / `confirm_large=True` |
| `insufficient_disk_space` | `download` | Free disk space is below required bytes plus the 100 MiB safety margin; report both figures and ask for another `--output` path |
| `started` | `download --background`, `start_download_job` | Save `job.job_id` and poll `jobs status` / `get_download_status` |
| `dry_run` | `download --dry-run` | Show the returned `plan` to the user |
| `no_matches` | `cloud download` | Widen filters or try ESGF STAC search |
| `error` | Any CLI command | Surface the `error` string cleanly |

Also surface any non-empty `warnings` (multiple variants, brandings, or grids), `hints` (CMIP6 to CMIP7 suggestions), and `notices` (dropped incomplete series under `--complete`, `sha256=null` files under `--probe-missing`, checksum conflicts, unknown sizes).

## 6. Large batches and timeouts

1. If planned size exceeds ~2 GB or ~10 large files, prefer `start_download_job` / `--background` over blocking calls so client tools do not time out.
2. Enable `segmented=True` / `--segmented` for `.nc` files >= 32 MiB.
3. For paired multi-experiment or multi-variable analysis, combine `--complete`, `--one-member`, and `--with-cell-measures`.
4. Always forward `CMIPGET_LOCAL_ROOTS` or user-supplied cluster paths via `local_roots` / `--local-root`.

## 7. Built-in safety checks

- Size caps: `10 GiB` ESGF confirmation limit and `5 stores` cloud Zarr limit by default.
- SSRF and redirect controls on untrusted discovery hosts: remote STAC, Solr, THREDDS, and cloud catalog URLs block loopback, private, link-local, and cloud metadata IPs, restrict redirects to same-origin, and cap response sizes. Private addresses are permitted only in explicit user `--mirror`, `mirrors.toml`, and exported lists.
- Symlink containment and portable manifests: destination paths reject symlinks escaping `output_dir`, and `manifest.json` records relative paths for downloaded files under cross-process locks.
- Proxy credential isolation: detached worker `config.json` strips proxy URLs and passes them via `CMIPGET_WORKER_PROXY`.

## Job handoff

Pass a CSV path in `requirements` and inspect actual members and status in `coverage`. Resolve `incomplete_requirements` before transfer. Read shared `authorization`, `runtime` and `handoff` via `get_download_status`. Only cancel the requested job. Supply its current `authorization.plan_sha256` when cancelling via MCP. A `review_authorization` response leaves the job untouched. Use `verify_local_files(path, plans=[...], additional_paths=[...], scientific=True)` for split manifests.

If `run_approved_plan` returns `status="approval_required"`, retain the returned `plan_id` and wait for approval. No job has started.
