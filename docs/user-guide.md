# cmipget Complete User Guide (For Human Researchers & Operators)

> **Quick Navigation**: [Project Home](../README.md) · [Copy-Paste AI Prompts](prompts.md) · [AI Agent & MCP Guide](agent-guide.md) · [中文使用手册](user-guide_zh.md)

## Contents

- [1. Installation & Runtimes](#1-installation--runtimes)
- [2. CMIP7 vs CMIP6 & Migrating from acccmip6](#2-cmip7-vs-cmip6--migrating-from-acccmip6)
- [3. Complete CLI Command Reference](#3-complete-cli-command-reference)
- [4. Directory Layouts, manifest.json & Provenance](#4-directory-layouts-manifestjson--provenance)
- [5. Advanced Configuration: Mirrors, Local Pools, Proxies & Segmented Range](#5-advanced-configuration-mirrors-local-pools-proxies--segmented-range)
- [6. Complete Python SDK Usage](#6-complete-python-sdk-usage)
- [7. Environment Variables & Config Files](#7-environment-variables--config-files)
- [8. Troubleshooting FAQ](#8-troubleshooting-faq)

---

## 1. Installation & Runtimes

`cmipget` is pure Python (`py3-none-any`, `requires-python = ">=3.10"`), requiring no Rust compiler or native build toolchain.

### 1.1 Standard Installation (ESGF-NG Search + Download + CLI + SDK + MCP + Skill)

```bash
pip install cmipget
```

Core dependencies (`httpx`, `pydantic`, `typer`, `rich`, `mcp`) are bundled by default so CLI, Python SDK, and `cmipget mcp` work out of the box.

### 1.2 Zero-Install Execution (`uvx`)

If you use [uv](https://docs.astral.sh/uv/), run any command without modifying your environment:

```bash
uvx cmipget --help
uvx cmipget search -p cmip7 -e historical -v tas -f mon --one-member
```

### 1.3 Optional `cmipget[cloud]` Extra (Third-Party Pangeo GCS / AWS Zarr Export)

`cmipget cloud search` works with the base install; add `cmipget[cloud]` when exporting cloud Zarr stores to local NetCDF4 files:

```bash
pip install "cmipget[cloud]"
```

> Note: `cmipget[cloud]` requires `xarray>=2025.1`, `zarr>=2.16`, `aiohttp>=3.11`, `fsspec`, `gcsfs`, `s3fs`, `h5netcdf`, and `cftime`.

### 1.4 Installing the Agent Skill or Generating MCP Config

```bash
cmipget skill install --target agents      # targets: agents | claude | codex | cursor | antigravity | custom
cmipget mcp config                         # prints ready-to-paste MCP client JSON
```

---

## 2. CMIP7 vs CMIP6 & Migrating from acccmip6

`cmipget` queries the **ESGF-NG STAC API** (`discovery.west.esgf.io` and `discovery.east.esgf.io`) natively across **CMIP7 (`MIP-DRS7`)**, **CMIP6**, and `-p all`. See also [skills/cmipget-agent/references/cmip7-vs-cmip6.md](../skills/cmipget-agent/references/cmip7-vs-cmip6.md).

### 2.1 Key Schema Differences

| Concept | CMIP6 | CMIP7 (`MIP-DRS7`) | How `cmipget` Handles It |
|---|---|---|---|
| MIP Table | `table_id` (e.g. `Amon`, `Omon`) | Removed; replaced by `frequency` + `realm` + `variable_branding_suffix` | Use `-t` for CMIP6; `-f`, `-r`, `-b` for CMIP7 |
| Scenario IDs | `ssp119`, `ssp126`, `ssp245`, `ssp370`, `ssp585` | `scen7-vl`, `scen7-l`, `scen7-m`, `scen7-ml`, `scen7-h` (plus `esm-*`, `scen7-ln`, `SSP2-com-CMIP7`) | Legacy CMIP6 IDs under `-p cmip7` emit explicit `hints` without silent rewriting |
| Variable Specificity | `variable_id` + `table_id` | `variable_id` + `variable_branding_suffix` (e.g. `tas` + `tavg-h2m-hxy-u`) | Ambiguity `warnings` flag multiple brandings if `-b` is omitted |
| Region | Not in DRS | Native `region` (e.g. `glb`, `nh`, `sh`, `grl`, `ata`, `30S-90S`) | Filter via `--region` |
| Member | `variant_label` / `member_id` | `variant_label` | Filter via `-rlzn` / `--variant` or `--one-member` |

### 2.2 Scenario Hints Table

| Emissions Tier | CMIP6 `experiment_id` | CMIP7 `experiment_id` |
|---|---|---|
| Historical | `historical`, `esm-hist` | `historical`, `esm-hist` |
| Very Low | `ssp119` | `scen7-vl`, `esm-scen7-vl` |
| Low | `ssp126` | `scen7-l`, `esm-scen7-l`, `scen7-ln`, `esm-scen7-ln` |
| Medium | `ssp245` | `scen7-m`, `esm-scen7-m`, `SSP2-com-CMIP7`, `esm-SSP2-com-CMIP7` |
| Medium-High | `ssp370` | `scen7-ml`, `esm-scen7-ml` |
| High | `ssp585` | `scen7-h`, `esm-scen7-h` |

### 2.3 `acccmip6`-Compatible Short Flags

Multi-value flags accept both repeated flags (`-m CESM2 -m CanESM5`) and comma-separated lists (`-m CESM2,CanESM5`):

- `-p, --project` (`cmip7` default, `cmip6`, `all`)
- `-m, --model` (`source_id`)
- `-e, --experiment` (`experiment_id`)
- `-v, --variable` (`variable_id`)
- `-f, --frequency` (`mon`, `day`, `1hr`, `3hr`, `6hr`, `yr`, `fx`)
- `-r, --realm` (`atmos`, `ocean`, `land`, `seaIce`, `aerosol`, ...)
- `-b, --branding` (CMIP7 `variable_branding_suffix`, e.g. `tavg-h2m-hxy-u`)
- `-t, --table` (CMIP6 `table_id`, e.g. `Amon`, `Omon`)
- `-yr, --years` (year filter, e.g. `2015-2100` or `2020`, filtering overlapping `.nc` slices)
- `-rlzn, --variant` (`variant_label`, e.g. `r1i1p1f1`)

### 2.4 Why Hints Never Rewrite Queries Silently

Because `ssp245` and `scen7-m` are scientifically distinct forcing experiments and different `branding_suffix` values denote different vertical levels or temporal aggregations, `cmipget` emits warnings/hints while faithfully honoring your exact flags.

---

## 3. Complete CLI Command Reference

Every operational CLI command supports `--json`, `--node auto|west|east`, and `--proxy <url>`.

### 3.1 `cmipget check` — CN/EN Term Resolution & Cross-Generation Validation

```bash
cmipget check "surface air temperature" "高排放" -p cmip7
cmipget check -p cmip7 -e ssp245 -t Amon -v tas --json
```

### 3.2 `cmipget facets` — Live ESGF-NG Facet Aggregation

Queries ESGF-NG `/aggregate` to inspect live models, experiments, variables, and frequencies:

```bash
cmipget facets -p cmip7 -v tas
cmipget facets -p cmip6 -e ssp245 -t Amon --fields source_id,experiment_id --json
```

### 3.3 `cmipget search` — Dataset Search

```bash
cmipget search -p cmip7 -e historical -v tas -f mon --one-member
cmipget search -p cmip6 -e historical,ssp585 -v tos -t Omon --one-member --complete --with-cell-measures
```

Key flags:
- `--one-member`: picks one member per `(source_id, experiment_id, variable_id)` (preferring `r1i1p1f1`, else lowest realization).
- `--complete`: filters out `(source_id, variant_label)` groups missing any queried `experiment_id × variable_id`; when combined with `--limit`, limits by complete groups rather than raw datasets.
- `--with-cell-measures`: automatically adds static grid/mask variables (`areacella`/`sftlf` for atmos, `areacello`/`sftof` for ocean) without polluting main ambiguity warnings.
- `--probe-missing`: opt-in scan of THREDDS `catalog.xml` + time-gap URL probing (`source="catalog_probe"` or `"guessed"`, `sha256=null`, surfaced in `notices`).
- `-yr / --years`: filters overlapping `.nc` time slices cleanly.

### 3.4 `cmipget plan` — Dry Size, Disk & Ambiguity Preview

```bash
cmipget plan -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon -yr 1990-2014 --one-member
```

Key flags: `-o/--output` (`./cmip_data`), `--layout` (`compact`|`drs`|`flat`), `--max-gb` (`10.0`), `--mirror`, `--local-root`.

### 3.5 `cmipget download` — Resilient & Accelerated Download

```bash
cmipget download -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon --one-member --segmented
cmipget download -o ./cmip_data -p cmip6 -e ssp245 -v tas -t Amon --one-member --yes --background --segmented
```

Key flags:
- `--concurrency` (`4`, `1..32`)
- `--segmented / --no-segmented` (multi-segment parallel HTTP Range for files >= `--segment-min-mb`, default `32` MB, `--segments 4`)
- `--solr-fallback / --no-solr-fallback` (default on; checksum/`tracking_id`-verified legacy CMIP6 ESGF Solr fallback)
- `--max-gb` (`10.0`) and `--yes` (confirm batches exceeding `--max-gb`)
- `--dry-run`, `--background`, `--verify / --no-verify`

### 3.6 `cmipget jobs` — Background Job Control

```bash
cmipget jobs list --json
cmipget jobs status <job_id> --json
cmipget jobs cancel <job_id> --json
```

Jobs persist in `CMIPGET_JOBS_DIR` (default `~/.cmipget/jobs`) with `.job.lock` and `worker.lock` serialization. Cancelling leaves `.part` files intact for later resume.

### 3.7 `cmipget verify` & `cmipget audit`

```bash
cmipget verify ./cmip_data --json
cmipget verify ./cmip_data --local-root /public/cmip_pool --json
cmipget audit ./cmip_data --json
```

- `verify`: offline check of size + SHA-256 against `manifest.json` (`ok`, `missing`, `size_mismatch`, `checksum_mismatch`, `no_checksum`).
- `audit`: online check against ESGF-NG STAC for `current`, `superseded`, `retracted`, `unindexed`, `cloud_mirror`, and `error`. Recommended before publishing analyses.

### 3.8 `cmipget export` — External Transfer Lists

```bash
cmipget export --format aria2c --out-file cmip.aria2 -p cmip7 -e historical -v tas -f mon --one-member
```

Formats: `urls`, `aria2c`, `wget` (atomic `.part` + portable SHA-256 check), `globus`, `opendap`, `kerchunk`.

### 3.9 `cmipget cloud` — Third-Party Pangeo GCS / AWS CMIP6 Zarr Mirrors

```bash
cmipget cloud search -v tos -e historical -t Omon --one-member --provider all
cmipget cloud download -v tos -e historical -t Omon -m CanESM5 -yr 2000-2014 --provider gcs --max-stores 1 -o ./cmip_data
```

Cloud Zarr mirrors cover **CMIP6 only**, are **not bit-identical to ESGF NetCDF files and lack ESGF SHA-256 checksums** (`source="cloud_zarr_gcs"` or `"cloud_zarr_aws"`), and enforce `--max-stores` (default `5`, override with `--yes` or higher `--max-stores`).

### 3.10 `cmipget mcp` & `cmipget skill`

```bash
cmipget mcp                                # start MCP stdio server
cmipget mcp config --command uvx           # uvx | python | cmipget
cmipget skill show
cmipget skill install --target antigravity # agents | claude | codex | cursor | antigravity | custom
```

---

## 4. Directory Layouts, `manifest.json` & Provenance

### 4.1 Output Layouts (`--layout`)

| Layout | Destination Path | Best For |
|---|---|---|
| `compact` (default) | `<out>/<project>/<experiment_id>/<variable_id>/<source_id>/<filename>.nc` | Clean, shallow browsing across models |
| `drs` | `<out>/<asset.local_path>` (falls back to `compact` when unavailable) | Preserving full ESGF DRS directory trees |
| `flat` | `<out>/<filename>.nc` | Simple single-directory scripts |

Every destination path undergoes per-component symlink containment checks to block directory escape.

### 4.2 Portable `manifest.json`

`manifest.json` updates are serialized with cross-process directory locks (corrupt manifests are backed up as `manifest.json.corrupt.<ts>` before reset). Files written inside `output_dir` are recorded with **portable relative paths**, so moving `./cmip_data` preserves offline `cmipget verify`. Reused `--local-root` files store `source="local_pool"` and require matching `--local-root` or `CMIPGET_LOCAL_ROOTS` during `verify`.

### 4.3 `source` Provenance Values

| `source` | Meaning | SHA-256 Available |
|---|---|---|
| `stac` | Official ESGF-NG STAC asset (or checksum/`tracking_id`-verified Solr replica) | Yes (when published) |
| `local_pool` | Reused from `--local-root` read-only pool | Same as asset |
| `catalog_probe` | Discovered via opt-in `--probe-missing` THREDDS `catalog.xml` | No (`null`) |
| `guessed` | Discovered via opt-in `--probe-missing` time-gap URL probe | No (`null`) |
| `cloud_zarr_gcs` / `cloud_zarr_aws` | Materialized from Pangeo GCS / AWS Zarr mirror | No |

---

## 5. Advanced Configuration: Mirrors, Local Pools, Proxies & Segmented Range

### 5.1 Custom Mirrors (`--mirror`, `CMIPGET_MIRRORS`, `mirrors.toml`)

Supports prefix rewrites (`prefer:`/`fallback:` optional, default `prefer`) and base URLs:

```bash
cmipget download ... --mirror "prefer:https://esgf-data1.llnl.gov=>https://mirror.myuni.edu"
export CMIPGET_MIRRORS="fallback:http://10.10.0.5/esgf-mirror/"
```

Default config path `${XDG_CONFIG_HOME:-~/.config}/cmipget/mirrors.toml`:

```toml
[[mirrors]]
match_prefix = "https://esgf-data1.llnl.gov/thredds/fileServer"
replace_prefix = "https://mirror.myuni.edu/esgf"
priority = "prefer"

[[mirrors]]
base_url = "http://10.10.0.5/cmip-mirror"
priority = "fallback"
```

### 5.2 Shared Read-Only Local Pools (`--local-root` / `CMIPGET_LOCAL_ROOTS`)

```bash
cmipget download -o ./exp_a ... --local-root /public/CMIP7 --local-root /scratch/cmip_cache
export CMIPGET_LOCAL_ROOTS="/public/CMIP7:/scratch/cmip_cache"  # ';' on Windows
```

### 5.3 Persistent Host Health Ranking (`host_stats.json`)

Saved in `${CMIPGET_CACHE_DIR:-~/.cache/cmipget}/host_stats.json`, tracking host success/failure streaks and EWMA throughput across sessions to prioritize fast, healthy ESGF replicas automatically.

### 5.4 Proxies & Background Credential Isolation

Supports `http://`, `https://`, `socks5://`, `socks5h://`. For `--background` jobs, proxy URLs (and any embedded credentials) are **stripped from persisted `config.json`** and passed solely via the `CMIPGET_WORKER_PROXY` environment variable.

### 5.5 Multi-Segment Range Acceleration

With `--segmented`, files >= `--segment-min-mb` (default `32` MB) are probed with `Range: bytes=0-0`; if the server returns `206 Partial Content` cleanly, `--segments` (default `4`) parallel Range workers stream into one pre-allocated file, falling back safely to single-stream download on segment error.

---

## 6. Complete Python SDK Usage

`CMIPClient` supports both `async with CMIPClient(...)` and blocking `*_sync(...)` helpers:

```python
from cmipget import CMIPClient, DownloadConfig, Query

client = CMIPClient(
    node="auto",
    local_roots=["/public/cmip_pool"],
    mirrors=["fallback:http://10.10.0.5/cmip-mirror/"],
)

# 1. Resolve phrases & inspect facets
terms = client.resolve_terms_sync(["surface air temperature", "ssp585"], project="cmip7")
facets = client.facets_sync(project="cmip7", fields=["source_id", "experiment_id"])

# 2. Build a download plan
query = Query(
    project="cmip7",
    source_id=["ACCESS-ESM1-6"],
    experiment_id=["historical"],
    variable_id=["tas"],
    frequency=["mon"],
    years="2000-2014",
    one_member=True,
    require_complete=False,
    with_cell_measures=False,
)
plan = client.plan_sync(query, output_dir="./cmip_data", layout="compact", max_total_gb=10.0)

# 3. Execute download & verify / audit / export
report = client.download_sync(
    plan,
    config=DownloadConfig(concurrency=4, segmented=True, segment_count=4),
)
verify_res = client.verify("./cmip_data")
audit_res = client.audit_sync("./cmip_data")
client.export(plan, fmt="aria2c", output_path="./cmip_data/files.aria2")
```

Async with progress callback, `PostProcessor`, background jobs, and cloud Zarr:

```python
import asyncio
from pathlib import Path
from cmipget import CMIPClient, DownloadConfig, PlannedFile, Query

class Hook:
    async def process(self, file_path: Path, item: PlannedFile) -> Path:
        return file_path

async def run() -> None:
    async with CMIPClient(timeout=30.0) as client:
        plan = await client.plan(
            Query(project="cmip6", experiment_id=["historical"], variable_id=["tos"], table_id=["Omon"], one_member=True),
            output_dir="./cmip6_tos",
        )
        await client.download(
            plan,
            config=DownloadConfig(segmented=True),
            post_processor=Hook(),
            on_progress=lambda name, done, total: None,
        )

asyncio.run(run())
```

---

## 7. Environment Variables & Config Files

| Name | Default | Purpose |
|---|---|---|
| `CMIPGET_CACHE_DIR` | `~/.cache/cmipget` | Stores `host_stats.json` and cached Pangeo Zarr catalog CSVs |
| `CMIPGET_MIRRORS` | Unset | Comma/newline-separated mirror rules (lower priority than `--mirror` / explicit `config_path`) |
| `${XDG_CONFIG_HOME:-~/.config}/cmipget/mirrors.toml` | `~/.config/cmipget/mirrors.toml` | User-wide mirror TOML config (`[[mirrors]]`) |
| `CMIPGET_LOCAL_ROOTS` | Unset | Read-only shared CMIP paths (`:` on POSIX, `;` on Windows) |
| `CMIPGET_JOBS_DIR` | `~/.cmipget/jobs` | Background job state, locks, logs, and reports |
| `CMIPGET_WORKER_PROXY` | Internal | Env var used to pass proxy URLs to detached worker processes without writing to disk |

---

## 8. Troubleshooting FAQ

1. **Zero datasets matched (`total_matched == 0`)?**
   - Make sure CMIP6 flags (`-t Amon`, `-e ssp245`) are not passed under default `-p cmip7`. Run `cmipget check` and `cmipget facets -p cmip7` first.
2. **Blocked at `10 GB` safety guard (`confirmation_required`)?**
   - Pass `--yes` or raise `--max-gb` after confirming size (or `confirm_large=True` in MCP). Consider `--background --segmented` for multi-GB batches.
3. **Slow or stalled ESGF downloads?**
   - `cmipget` aborts connections stalled below `20 KB/s` for `30 s`, updates `host_stats.json`, and fails over across replicas (including checksum-verified CMIP6 Solr fallback). Add `--segmented` for files >= 32 MB or switch discovery node with `--node east`.
4. **`verify` rejects a `local_pool` entry?**
   - Re-pass the same `--local-root` directories (or set `CMIPGET_LOCAL_ROOTS`) used when planning so `verify` is authorized to read those external paths.
5. **Why does a `--probe-missing` file have `sha256: null` and `audit` status `unindexed`?**
   - Probed files come from THREDDS `catalog.xml` or time-gap probes not yet cataloged in ESGF-NG STAC, so no official SHA-256 exists. Re-run `cmipget audit` later once ESGF-NG indexes the dataset.
6. **`cmipget cloud download` fails due to missing optional packages?**
   - Install `pip install "cmipget[cloud]"`. Pass `--proxy` if your network routes GCS/AWS requests through a local proxy.
