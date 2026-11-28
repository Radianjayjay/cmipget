---
name: cmipget-agent
description: >-
  Search, inspect, plan, and download CMIP7 and CMIP6 climate model datasets from
  ESGF-NG using cmipget (CLI --json or MCP tools). Use whenever a user asks in
  English or Chinese to query availability, check variables/models/scenarios, or
  download CMIP7 or CMIP6 NetCDF data to a local directory.
---

# cmipget-agent

Use `cmipget` to translate natural-language climate data requests into verified ESGF-NG STAC queries and safe, checksum-verified NetCDF downloads.

## Setup (pick whichever runtime is available)

- **If `cmipget` MCP tools are connected** (12 tools): `resolve_terms`, `list_facets`, `search_datasets`, `search_cloud_mirrors`, `plan_download`, `download_datasets`, `start_download_job`, `get_download_status`, `cancel_download_job`, `verify_local_files`, `audit_local_files`, `export_download_list`. (To materialize a cloud Zarr store to NetCDF4, use CLI `cmipget cloud download` or the Python SDK.)
- **If you have a shell (zero-install via `uvx` or local install)**:
  ```bash
  uvx cmipget --help        # or: pip install cmipget
  ```
  Always pass `--json` on CLI commands for clean structured output.

## Mandatory 5-step workflow

1. **Resolve CN/EN terms & check cross-generation differences**
   - Never guess CMIP7 scenario IDs (`scen7-h`, `scen7-m`, `esm-hist`), `branding_suffix`, or legacy CMIP6 `table_id`.
   - Run `cmipget check "<term1>" "<term2>" -p cmip7 --json` (or `resolve_terms`), and read `references/cmip7-vs-cmip6.md` if needed.
   - Use `-p cmip6` only when the user asks for CMIP6 (or `-p all` to compare across both).

2. **Check real availability on ESGF-NG**
   - List active models/experiments/variables:
     `cmipget facets -p cmip7 -v tas --json` (or `list_facets`).
   - Search matching datasets:
     `cmipget search -p cmip7 -e historical -v tas -f mon --one-member --json` (or `search_datasets`).
   - Use `--complete` when querying multiple experiments/variables so incomplete models are filtered out; add `--with-cell-measures` when area/land-fraction grids (`areacello`/`areacella`/`sftlf`) are needed.

3. **Build a download plan first (never blind-download)**
   - Run `cmipget plan -o <target_dir> ... --json` (or `plan_download`).
   - Inspect `files_to_download`, `bytes_to_download`, `disk_ok`, `exceeds_limit`, `warnings`, `notices`, and `hints`.
   - **Ambiguity & provenance check**: if `warnings` flags multiple `variant_label` / `branding_suffix` / `grid_label` values, ask the user or apply `--one-member` / `-b` / `--grid`. Always surface `notices` (e.g., `--probe-missing` unverified files with `sha256=null`, incomplete series dropped).
   - **Size & disk safety guard**: default limit is `10 GB` (`max_total_gb=10.0`). If `exceeds_limit` is true or `download` returns `status="confirmation_required"`, show exact file count and GB total and ask the user before passing `--yes` / `confirm_large=True`. On `status="insufficient_disk_space"`, stop and ask for another directory.

4. **Execute download**
   - Standard files (prefer `--segmented` for large >=32 MB NetCDF files):
     `cmipget download -o <target_dir> -p cmip7 -e historical -v tas -f mon --one-member --segmented --json`
   - Very large multi-GB batches (avoid command/MCP timeout):
     add `--background` (or call `start_download_job`), watch `status="started"`, monitor with `cmipget jobs status <job_id> --json` (or `get_download_status`), and cancel if needed via `cmipget jobs cancel <job_id> --json` (or `cancel_download_job`). Always check for `status="partial"` or `"failed"` rather than assuming full success.
   - Cluster / external tool transfer:
     `cmipget export --format aria2c --out-file cmip.aria2 ...` (supports `urls`, `aria2c`, `wget`, `globus`, `opendap`, `kerchunk`).

5. **Verify, audit & report**
   - Run `cmipget verify <target_dir> --json` (or `verify_local_files`), and `cmipget audit <target_dir> --json` (or `audit_local_files`) on existing datasets to detect retracted/superseded versions.
   - Report output directory, `manifest.json` path, downloaded/skipped/failed counts, SHA-256 verification status (`ok` vs `no_checksum`), provenance `source` (`stac` / `catalog_probe` / `guessed` / `local_pool` / `cloud_zarr_*`), and exact local file paths.

## Useful CLI flags (`acccmip6`-compatible aliases)

- `-p, --project` (`cmip7` default, `cmip6`, `all`)
- `-m, --model` (`source_id`, comma-separated or repeated)
- `-e, --experiment` (`experiment_id`)
- `-v, --variable` (`variable_id`)
- `-f, --frequency` (`mon`, `day`, `3hr`, `6hr`, `1hr`, `yr`, `fx`)
- `-r, --realm` (`atmos`, `ocean`, `land`, `seaIce`, `aerosol`, ...)
- `-b, --branding` (CMIP7 `variable_branding_suffix`, e.g. `tavg-h2m-hxy-u`)
- `-t, --table` (CMIP6 `table_id`, e.g. `Amon`, `Omon`)
- `-yr, --years` (year filter, e.g. `2015-2100` or `2020`)
- `-rlzn, --variant` (e.g. `r1i1p1f1`), or `--one-member`
- `--complete` (filter out model/member groups missing any queried `experiment x variable`)
- `--with-cell-measures` (automatically attach `areacello`/`areacella`/`sftlf`/`sftof` static grids)
- `--local-root` (reuse existing read-only CMIP directories without re-downloading; `CMIPGET_LOCAL_ROOTS`)
- `--layout` (`compact` default, `drs`, `flat`)
- `--segmented / --no-segmented` (multi-segment parallel HTTP Range download)
- `--solr-fallback / --no-solr-fallback` (checksum-verified CMIP6 ESGF Solr replica fallback, default on)
- `--probe-missing` (opt-in: check THREDDS `catalog.xml` + time gaps for unindexed `.nc` files; `source='catalog_probe'|'guessed'`, `sha256=null`)
- `--mirror` (custom mirror base URL or `src=>dst` rewrite on `plan`/`download`/`export`; reads `~/.config/cmipget/mirrors.toml`)
- `cmipget cloud search` / `cmipget cloud download` (third-party Pangeo GCS & AWS CMIP6 cloud Zarr mirrors; `cloud download` enforces `--max-stores` guard and requires `pip install "cmipget[cloud]"`)
