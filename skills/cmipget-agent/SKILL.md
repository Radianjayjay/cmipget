---
name: cmipget-agent
description: >-
  Use cmipget for CMIP7 and CMIP6 climate model data on ESGF. Search models,
  experiments, variables and members, estimate storage, export links, download
  NetCDF files, monitor or recover jobs, verify manifests and audit versions.
  Use for Chinese requests such as 查模式、估算体积、断点续传、查下载进度、校验文件.
---

# cmipget

Reply in the user's language. Start with the requested result. Prefer configured cmipget MCP tools. Otherwise use the installed CLI with `--json` for operational commands. Check `cmipget --version` and command help when a feature is unavailable. Paths and job IDs belong to the host running cmipget.

## Choose the starting point

| Request | First action | Stop condition |
|---|---|---|
| “有哪些模式？” / availability | `search_datasets` or `cmipget search` | Return matches, scope and gaps. |
| Offline cache / WCRP CV / release alerts | `manage_catalog` or `cmipget catalog` (`offline`, `sync-cv`, `subscribe`, `check-subscriptions`) | Return cached/CV/alert results. Subscriptions are notify-only and never auto-download. |
| Size or plan only | `plan_download` or `cmipget plan create` | Report the plan. Do not approve or transfer. |
| Export a list | `export_download_list` or `cmipget export` | Return paths and format. Do not fetch the data. |
| “下到哪了？” / job status | `get_download_status(job_id)` or `cmipget jobs status JOB_ID` | Report current progress. If the ID is unknown, list jobs first. |
| Node outage / slow mirror / stalled transfer | `check_environment` (`cmipget doctor --json`), `diagnose_download(path)`, then `repair_download(path, dry_run=True)` | Separate search/catalog/file outages, active writer lock, and HTTP 429 cooldown (`retry_at`) before changing anything. |
| Existing files | `verify_local_files` for integrity, `audit_scientific_data` for local metadata, `audit_local_files` for online versions, `adopt_local_files` to index existing dirs | Run only requested checks. Pass `summary_only=True` or `issues_only=True` for large dirs. Use `acquisition_report` for provenance. |
| Paper citations & reproducibility | `generate_citations` (`cmipget cite ./cmip_data --lock cmipget.lock`) or `reproduce_lockfile` (`cmipget reproduce cmipget.lock -o ./data`) | Return Markdown/BibTeX/CSV citations or a safe reproduction plan; wait for approval before downloading. |
| Clean up old jobs | `prune_jobs(dry_run=True)` or `cmipget jobs prune --dry-run --json` | Preview removed jobs/orphaned `.transfers/` before passing `dry_run=False`. |
| Interactive setup | `cmipget dashboard ./cmip_data` | Explain Search → Plan → Transfers. Keep the local control link private. |

## New downloads in five steps

### 1. Resolve the request

Use `resolve_terms` or `cmipget check` for unfamiliar terms. Preserve the requested generation. Use [the identifier guide](references/cmip7-vs-cmip6.md) for CMIP6 tables and CMIP7 branding, regions and scenarios. Never silently translate an experiment into another generation.

### 2. Check live availability

Use `list_facets` and `search_datasets` to check the requested model, experiment, variable, frequency, grid and member. Use `require_complete=True` for complete comparisons and `with_cell_measures=True` for area weights when requested. Report incomplete discovery separately from genuine zero hits. For CMIP6, targeted model and variable searches fall back to Solr on empty or failed STAC queries.

```bash
cmipget check tas historical -p cmip7 --json
cmipget search -p cmip7 -e historical -v tas -f mon --one-member --json
```

Use `--one-member` only when a representative member is acceptable. For Pangeo CMIP6 Zarr, discover with `search_cloud_mirrors` and export via `cmipget cloud download` or the Python SDK. Respect cloud store limits.

### 3. Review the plan

Use `plan_download(freeze_plan=True)` for a reproducible selection. MCP returns a flat plan with `plan_id`. CLI `plan create` returns `plan_id`, `approved` and a nested `plan`.

```bash
cmipget plan create -p cmip6 -m ACCESS-CM2 -e historical -t Amon -v tas \
  -yr 2000-2014 --one-member -o ./cmip_data --json
```

- Inspect `coverage`, `files_to_download`, `bytes_to_download`, `disk_ok`, `exceeds_limit`, `warnings`, `notices` and `hints`. Years select overlapping whole files. Flag missing SHA-256 and unverified probes.
- For a server-side CSV pass `requirements` or `--requirements`. Resolve zero, error and ambiguous rows. Ask before resolving ambiguous members, grids or branding. Respect existing choices.
- Stop on `insufficient_disk_space`. Ask before downloading over 10 GB, any unknown size, or a lower user limit. Respect `confirmation_required`. Show the exact scope and size before requesting approval.

### 4. Execute only the authorized scope

For a frozen plan, use the same host, user and `CMIPGET_JOBS_DIR`. Substitute the returned ID. After explicit approval, run `cmipget plan approve PLAN_ID --json` through the CLI. Add `--yes` only when the user accepted the flagged size. MCP cannot grant approval. With MCP alone, provide the approval command and wait for the approved plan.

Use **one** of `run_approved_plan(plan_id)` or `cmipget run PLAN_ID --json`. On success read top-level `job_id` from MCP. The CLI returns `status="started"` with the ID at `job.job_id`. If MCP returns `approval_required`, keep the returned `plan_id` and wait for explicit approval. Never substitute a new search for an approved selection. For an authorized fresh query, `download_datasets` runs in the foreground and `start_download_job` returns `job.job_id` on success. Use background execution for multi-GB transfers.

- Read `job.authorization`, `runtime` and `handoff` before intervention. Use the current `job.authorization.plan_sha256` for `control_download_job` and `cancel_download_job`. Only change the requested job. Retry returns a new ID.
- Report `session_bps` separately from accounted bytes. Respect active HTTP 429/503 cooldowns (`retry_at`): do not kill or duplicate jobs while single-probe cooldown recovery is active. Never run two writers in one directory (`Cannot lock transfer queue` indicates an active writer). Do not delete `.part` files manually—segmented fallback preserves contiguous prefixes losslessly. Recheck repair size after hashing. Keep pending checks separate from verified files.

### 5. Verify and report

After transfer, inspect terminal status and run `verify_local_files` or `cmipget verify ./cmip_data --json`. For split manifests pass JSON **file paths** in `plans`, other directories in `additional_paths` and optionally `scientific=True`. For version checks, distinguish an index miss from a confirmed retraction.

Report output and manifest paths, downloaded/skipped/failed counts, pending checks, `ok` versus `no_checksum`, source and saved file paths. Summarize long lists with the manifest location. Never claim a submitted job is complete.
