---
name: cmipget-agent
description: >-
  Search, inspect, plan, and download CMIP7 and CMIP6 climate model datasets from
  ESGF-NG using cmipget (CLI --json or MCP tools). Use whenever a user asks in
  English or Chinese to query availability, check variables/models/scenarios, or
  download CMIP7 or CMIP6 NetCDF data to a local directory.
---

# cmipget-agent

Use `cmipget` to turn natural-language climate data requests into verified ESGF-NG STAC queries and checksum-checked NetCDF downloads.

## Setup

- If `cmipget` MCP tools are connected (12 tools): `resolve_terms`, `list_facets`, `search_datasets`, `search_cloud_mirrors`, `plan_download`, `download_datasets`, `start_download_job`, `get_download_status`, `cancel_download_job`, `verify_local_files`, `audit_local_files`, `export_download_list`. (Materializing a cloud Zarr store to NetCDF4 uses CLI `cmipget cloud download` or the Python SDK.)
- If using the shell (`uvx` or local install): run `uvx cmipget --help` or `cmipget --help`, and pass `--json` on operational commands.

## 5-step workflow

1. Resolve terms and check CMIP7 vs CMIP6 differences:
   - Never guess CMIP7 scenario IDs (`scen7-h`, `scen7-m`, `esm-hist`), `branding_suffix`, or CMIP6 `table_id`.
   - Run `cmipget check "<term1>" "<term2>" -p cmip7 --json` (or `resolve_terms`), and read `references/cmip7-vs-cmip6.md` when needed.
   - Use `-p cmip6` only when CMIP6 is requested (or `-p all` to compare both).

2. Check live ESGF-NG availability:
   - List active facets: `cmipget facets -p cmip7 -v tas --json` (or `list_facets`).
   - Search datasets: `cmipget search -p cmip7 -e historical -v tas -f mon --one-member --json` (or `search_datasets`).
   - Add `--complete` when querying multiple experiments or variables so incomplete models are dropped; add `--with-cell-measures` when `areacello`/`areacella`/`sftlf`/`sftof` grids are needed.

3. Plan before downloading:
   - Run `cmipget plan -o <target_dir> ... --json` (or `plan_download`).
   - Inspect `files_to_download`, `bytes_to_download`, `disk_ok`, `exceeds_limit`, `warnings`, `notices`, and `hints`.
   - If `warnings` lists multiple `variant_label`, `branding_suffix`, or `grid_label` values, ask the user or filter with `--one-member` / `-b` / `--grid`. Always surface `notices` (such as `--probe-missing` `sha256=null` files or dropped incomplete series).
   - Default confirmation threshold is `10 GB` (`max_total_gb=10.0`). If `exceeds_limit` is true or `download` returns `status="confirmation_required"`, show exact file count and GB total and ask before passing `--yes` / `confirm_large=True`. On `status="insufficient_disk_space"`, stop and ask for another directory.

4. Download:
   - Standard transfers (enable `--segmented` for files >= 32 MB):
     `cmipget download -o <target_dir> -p cmip7 -e historical -v tas -f mon --one-member --segmented --json`
   - Large multi-GB batches (avoid command/MCP timeout):
     pass `--background` (or call `start_download_job`), confirm `status="started"`, poll `cmipget jobs status <job_id> --json` (or `get_download_status`), and cancel with `cmipget jobs cancel <job_id> --json` (or `cancel_download_job`) if needed. Always inspect `status` for `"partial"` or `"failed"`.
   - External cluster transfer: `cmipget export --format aria2c --out-file cmip.aria2 ...` (`urls`, `aria2c`, `wget`, `globus`, `opendap`, `kerchunk`).

5. Verify, audit, and report:
   - Run `cmipget verify <target_dir> --json` (or `verify_local_files`), and `cmipget audit <target_dir> --json` (or `audit_local_files`) on existing datasets to catch `retracted` or `superseded` versions.
   - Report the output directory, `manifest.json` path, downloaded/skipped/failed counts, SHA-256 status (`ok` vs `no_checksum`), provenance `source` (`stac`, `catalog_probe`, `guessed`, `local_pool`, `cloud_zarr_*`), and saved file paths.

## Common CLI flags (`acccmip6`-compatible aliases)

- `-p, --project`: `cmip7` (default), `cmip6`, `all`
- `-m, --model`: `source_id` (comma-separated or repeated)
- `-e, --experiment`: `experiment_id`
- `-v, --variable`: `variable_id`
- `-f, --frequency`: `mon`, `day`, `3hr`, `6hr`, `1hr`, `yr`, `fx`
- `-r, --realm`: `atmos`, `ocean`, `land`, `seaIce`, `aerosol`, ...
- `-b, --branding`: CMIP7 `variable_branding_suffix` (e.g. `tavg-h2m-hxy-u`)
- `-t, --table`: CMIP6 `table_id` (e.g. `Amon`, `Omon`)
- `-yr, --years`: year filter (e.g. `2015-2100` or `2020`)
- `-rlzn, --variant`: e.g. `r1i1p1f1`, or `--one-member`
- `--complete`: keep only model/member groups covering all queried `experiment x variable` pairs
- `--with-cell-measures`: attach `areacello`/`areacella`/`sftlf`/`sftof` static grids
- `--local-root`: reuse read-only local CMIP directories (`CMIPGET_LOCAL_ROOTS`)
- `--layout`: `compact` (default), `drs`, `flat`
- `--segmented / --no-segmented`: multi-segment parallel HTTP Range download
- `--solr-fallback / --no-solr-fallback`: checksum-verified CMIP6 ESGF Solr fallback (default on)
- `--probe-missing`: opt-in THREDDS `catalog.xml` and time-gap scan (`source='catalog_probe'|'guessed'`, `sha256=null`)
- `--mirror`: mirror base URL or `src=>dst` rewrite on `plan`/`download`/`export` (also reads `~/.config/cmipget/mirrors.toml`)
- `cmipget cloud search` / `cmipget cloud download`: Pangeo GCS/AWS CMIP6 Zarr mirrors (`--max-stores` guard; export requires `pip install "cmipget[cloud]"`)
