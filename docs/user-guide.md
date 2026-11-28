# cmipget user guide

Other guides: [Project README](../README.md) · [Copy-paste prompts](prompts.md) · [Agent & MCP guide](agent-guide.md) · [中文手册](user-guide_zh.md)

## Contents

- [1. Installation and runtimes](#1-installation-and-runtimes)
- [2. CMIP7 vs CMIP6 and migrating from acccmip6](#2-cmip7-vs-cmip6-and-migrating-from-acccmip6)
- [3. CLI command reference](#3-cli-command-reference)
- [4. Directory layouts, manifest.json, and provenance](#4-directory-layouts-manifestjson-and-provenance)
- [5. Mirrors, shared local pools, proxies, and segmented downloads](#5-mirrors-shared-local-pools-proxies-and-segmented-downloads)
- [6. Python SDK](#6-python-sdk)
- [7. Environment variables and config files](#7-environment-variables-and-config-files)
- [8. Troubleshooting FAQ](#8-troubleshooting-faq)

## 1. Installation and runtimes

`cmipget` is a pure Python package (`py3-none-any`, `requires-python = ">=3.10"`). It needs no Rust or C compiler.

### 1.1 Standard install

```bash
pip install cmipget
```

The base package installs `httpx`, `pydantic`, `typer`, `rich`, and `mcp`, so the CLI, Python SDK, and `cmipget mcp` server work immediately.

### 1.2 Zero-install execution with `uvx`

If you use [uv](https://docs.astral.sh/uv/), you can run commands without installing into a project environment:

```bash
uvx cmipget --help
uvx cmipget search -p cmip7 -e historical -v tas -f mon --one-member
```

### 1.3 Optional cloud extra `cmipget[cloud]`

`cmipget cloud search` works with the base install. To materialize third-party Pangeo GCS or AWS CMIP6 Zarr stores as local NetCDF4 files via `cmipget cloud download`, install the `cloud` extra:

```bash
pip install "cmipget[cloud]"
```

This adds `xarray>=2025.1`, `zarr>=2.16`, `aiohttp>=3.11`, `fsspec`, `gcsfs`, `s3fs`, `h5netcdf`, and `cftime`.

### 1.4 Installing the agent skill or printing MCP config

```bash
cmipget skill install --target agents      # targets: agents | claude | codex | cursor | antigravity | custom
cmipget mcp config                         # prints MCP JSON config (supports --command uvx | python | cmipget)
```

## 2. CMIP7 vs CMIP6 and migrating from acccmip6

`cmipget` queries the ESGF-NG STAC APIs (`discovery.west.esgf.io` and `discovery.east.esgf.io`). It defaults to `cmip7`, supports `-p cmip6`, and can search both with `-p all`. See [cmip7-vs-cmip6.md](../skills/cmipget-agent/references/cmip7-vs-cmip6.md) for the quick lookup table.

### 2.1 Schema differences

| Concept | CMIP6 | CMIP7 (`MIP-DRS7`) | `cmipget` flags |
|---|---|---|---|
| MIP table | `table_id` (such as `Amon`, `Omon`) | Removed; split into `frequency`, `realm`, and `variable_branding_suffix` | `-t` for CMIP6; `-f`, `-r`, `-b` for CMIP7 |
| Scenario IDs | `ssp119`, `ssp126`, `ssp245`, `ssp370`, `ssp585` | `scen7-vl`, `scen7-l`, `scen7-m`, `scen7-ml`, `scen7-h` (plus `esm-*`, `scen7-ln`, `SSP2-com-CMIP7`) | Passing `ssp245` under `-p cmip7` emits hints without changing your flags |
| Variable specificity | `variable_id` + `table_id` | `variable_id` + `variable_branding_suffix` (such as `tas` + `tavg-h2m-hxy-u`) | Omitting `-b` emits ambiguity warnings if multiple brandings match |
| Region | Not in DRS | Native `region` (such as `glb`, `nh`, `sh`, `grl`, `ata`, `30S-90S`) | `--region` |
| Member | `variant_label` / `member_id` | `variant_label` | `-rlzn` / `--variant` or `--one-member` |

### 2.2 Scenario mapping hints

| Emissions level | CMIP6 `experiment_id` | CMIP7 `experiment_id` (concentration / emissions driven) |
|---|---|---|
| Historical | `historical`, `esm-hist` | `historical`, `esm-hist` |
| Very low | `ssp119` | `scen7-vl`, `esm-scen7-vl` |
| Low | `ssp126` | `scen7-l`, `esm-scen7-l`, `scen7-ln`, `esm-scen7-ln` |
| Medium | `ssp245` | `scen7-m`, `esm-scen7-m`, `SSP2-com-CMIP7`, `esm-SSP2-com-CMIP7` |
| Medium-high | `ssp370` | `scen7-ml`, `esm-scen7-ml` |
| High | `ssp585` | `scen7-h`, `esm-scen7-h` |

### 2.3 Short flags (compatible with `acccmip6`)

List flags accept comma-separated values (`-m CESM2,CanESM5`) or repeated flags (`-m CESM2 -m CanESM5`):

- `-p, --project`: `cmip7` (default), `cmip6`, `all`
- `-m, --model`: `source_id`
- `-e, --experiment`: `experiment_id`
- `-v, --variable`: `variable_id`
- `-f, --frequency`: `mon`, `day`, `1hr`, `3hr`, `6hr`, `yr`, `fx`
- `-r, --realm`: `atmos`, `ocean`, `land`, `seaIce`, `aerosol`, and similar realms
- `-b, --branding`: CMIP7 `variable_branding_suffix` (such as `tavg-h2m-hxy-u`)
- `-t, --table`: CMIP6 `table_id` (such as `Amon`, `Omon`)
- `-yr, --years`: year filter (`2015-2100` or `2020`), used to keep only overlapping `.nc` time slices
- `-rlzn, --variant`: member label such as `r1i1p1f1`

### 2.4 Why hints do not rewrite your query

CMIP6 `ssp245` and CMIP7 `scen7-m` do not share identical radiative forcing setups, and different `variable_branding_suffix` values denote different vertical levels or spatial averages. `cmipget` surfaces suggested mappings in `hints` and `warnings` and runs the exact query you asked for.

## 3. CLI command reference

Operational commands accept `--json`, `--node auto|west|east`, and `--proxy <url>`.

### 3.1 `cmipget check`: term lookup and validation

Resolves Chinese or English phrases and checks CMIP6 vs CMIP7 flag combinations:

```bash
cmipget check "surface air temperature" "高排放" -p cmip7
cmipget check -p cmip7 -e ssp245 -t Amon -v tas --json
```

### 3.2 `cmipget facets`: live availability counts

Queries ESGF-NG `/aggregate` to inspect live models, experiments, variables, and frequencies:

```bash
cmipget facets -p cmip7 -v tas
cmipget facets -p cmip6 -e ssp245 -t Amon --fields source_id,experiment_id --json
```

### 3.3 `cmipget search`: dataset search

```bash
cmipget search -p cmip7 -e historical -v tas -f mon --one-member
cmipget search -p cmip6 -e historical,ssp585 -v tos -t Omon --one-member --complete --with-cell-measures
```

Useful flags:
- `--one-member`: picks one member per `(source_id, experiment_id, variable_id)`, preferring `r1i1p1f1`, else the lowest numbered member.
- `--complete`: drops any `(source_id, variant_label)` group missing one or more queried `experiment_id` x `variable_id` pairs. With `--limit`, limits by complete groups rather than raw datasets.
- `--with-cell-measures`: adds static grid/mask variables (`areacella`/`sftlf` for atmos, `areacello`/`sftof` for ocean) without mixing them into main ambiguity warnings.
- `--probe-missing`: opt-in scan of THREDDS `catalog.xml` and adjacent time-gap URLs (`source="catalog_probe"` or `"guessed"`, `sha256=null`, noted in `notices`).
- `-yr / --years`: filters `.nc` files whose filename date span overlaps the requested years.
- `--limit`: maximum items returned (default `50`).

### 3.4 `cmipget plan`: size, disk, and ambiguity preview

```bash
cmipget plan -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon -yr 1990-2014 --one-member
```

Extra flags: `-o/--output` (default `./cmip_data`), `--layout` (`compact`|`drs`|`flat`), `--max-gb` (`10.0`), `--mirror`, `--local-root`.

### 3.5 `cmipget download`: downloads and acceleration

```bash
cmipget download -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon --one-member --segmented
cmipget download -o ./cmip_data -p cmip6 -e ssp245 -v tas -t Amon --one-member --yes --background --segmented
```

Control flags:
- `--concurrency`: parallel files (default `4`, range `1..32`)
- `--segmented / --no-segmented`: parallel HTTP Range slices for files at or above `--segment-min-mb` (default `32` MB, `--segments 4`)
- `--solr-fallback / --no-solr-fallback`: checksum or `tracking_id` verified legacy CMIP6 ESGF Solr fallback when primary URLs fail (default on)
- `--max-gb` and `--yes`: blocks transfers larger than `--max-gb` (default `10.0` GB) unless `--yes` is passed, returning `status="confirmation_required"` in `--json`
- `--dry-run`, `--background`, `--verify / --no-verify`

### 3.6 `cmipget jobs`: background job control

```bash
cmipget jobs list --json
cmipget jobs status <job_id> --json
cmipget jobs cancel <job_id> --json
```

Jobs are stored under `CMIPGET_JOBS_DIR` (default `~/.cmipget/jobs`), protected by `.job.lock` and `worker.lock`. Cancelling preserves `.part` files so a later run can resume.

### 3.7 `cmipget verify` and `cmipget audit`

```bash
cmipget verify ./cmip_data --json
cmipget verify ./cmip_data --local-root /public/cmip_pool --json
cmipget audit ./cmip_data --json
```

- `verify`: checks file sizes and SHA-256 digests offline against `manifest.json` (`ok`, `missing`, `size_mismatch`, `checksum_mismatch`, `no_checksum`). Reused local-pool files need the matching `--local-root` or `CMIPGET_LOCAL_ROOTS`.
- `audit`: checks `manifest.json` online against ESGF-NG STAC for `current`, `superseded`, `retracted`, `unindexed`, `cloud_mirror`, and `error`.

### 3.8 `cmipget export`: external transfer lists

```bash
cmipget export --format aria2c --out-file cmip.aria2 -p cmip7 -e historical -v tas -f mon --one-member
```

Supported formats: `urls`, `aria2c`, `wget` (atomic `.part` transfer and portable SHA-256 verification), `globus`, `opendap`, `kerchunk`.

### 3.9 `cmipget cloud`: third-party Pangeo GCS / AWS CMIP6 Zarr mirrors

```bash
cmipget cloud search -v tos -e historical -t Omon --one-member --provider all
cmipget cloud download -v tos -e historical -t Omon -m CanESM5 -yr 2000-2014 --provider gcs --max-stores 1 -o ./cmip_data
```

Cloud Zarr mirrors cover CMIP6 only, are not bit-identical to ESGF NetCDF binaries, and carry no ESGF SHA-256 (`source="cloud_zarr_gcs"` or `"cloud_zarr_aws"`). `cloud download` caps each call at `--max-stores 5` unless `--yes` or a higher limit is passed. Use `--refresh` to update the cached catalog index.

### 3.10 `cmipget mcp` and `cmipget skill`

```bash
cmipget mcp                                # start MCP stdio server
cmipget mcp config --command uvx           # uvx | python | cmipget
cmipget skill show
cmipget skill install --target antigravity # agents | claude | codex | cursor | antigravity | custom
```

## 4. Directory layouts, `manifest.json`, and provenance

### 4.1 Output layouts (`--layout`)

| Layout | Destination path | Best for |
|---|---|---|
| `compact` (default) | `<out>/<project>/<experiment_id>/<variable_id>/<source_id>/<filename>.nc` | Shallow directories grouped by experiment, variable, and model |
| `drs` | `<out>/<asset.local_path>` (falls back to `compact` when missing) | Matching full ESGF DRS trees |
| `flat` | `<out>/<filename>.nc` | Single-folder batch scripts |

Before writing to disk, every target path checks each component for symlinks and blocks directory escape.

### 4.2 Portable `manifest.json`

Updates to `manifest.json` are serialized with directory locks, and corrupt manifests are backed up to `manifest.json.corrupt.<ts>` before reset. Files written inside `output_dir` use relative paths so moving the folder preserves offline `cmipget verify`. Reused `--local-root` entries store `source="local_pool"` and require matching `--local-root` or `CMIPGET_LOCAL_ROOTS` on `verify`.

### 4.3 `source` values

| `source` | Meaning | SHA-256 present |
|---|---|---|
| `stac` | ESGF-NG STAC asset, or checksum/`tracking_id`-verified Solr replica | Yes (when published) |
| `local_pool` | Reused from `--local-root` read-only pool | Same as asset |
| `catalog_probe` | Discovered via `--probe-missing` THREDDS `catalog.xml` | No (`null`) |
| `guessed` | Discovered via `--probe-missing` time-gap URL probe | No (`null`) |
| `cloud_zarr_gcs` / `cloud_zarr_aws` | Exported from a Pangeo GCS or AWS Zarr mirror | No |

## 5. Mirrors, shared local pools, proxies, and segmented downloads

### 5.1 Mirrors (`--mirror`, `CMIPGET_MIRRORS`, `mirrors.toml`)

Supports prefix rewrites and base URLs, with optional `prefer:` (default) or `fallback:` priority:

```bash
cmipget download ... --mirror "prefer:https://esgf-data1.llnl.gov=>https://mirror.myuni.edu"
export CMIPGET_MIRRORS="fallback:http://10.10.0.5/esgf-mirror/"
```

Default file path `${XDG_CONFIG_HOME:-~/.config}/cmipget/mirrors.toml`:

```toml
[[mirrors]]
match_prefix = "https://esgf-data1.llnl.gov/thredds/fileServer"
replace_prefix = "https://mirror.myuni.edu/esgf"
priority = "prefer"

[[mirrors]]
base_url = "http://10.10.0.5/cmip-mirror"
priority = "fallback"
```

Private or LAN URLs are allowed in user-configured mirrors and exports. Untrusted URLs returned by remote STAC, Solr, THREDDS, or cloud catalogs pass SSRF checks that block private, loopback, link-local, and cloud metadata addresses and only allow same-origin redirects.

### 5.2 Shared read-only pools (`--local-root` / `CMIPGET_LOCAL_ROOTS`)

```bash
cmipget download -o ./exp_a ... --local-root /public/CMIP7 --local-root /scratch/cmip_cache
export CMIPGET_LOCAL_ROOTS="/public/CMIP7:/scratch/cmip_cache"  # ';' on Windows
```

`cmipget` never modifies files in a local pool; it skips downloading when filename and size or checksum match.

### 5.3 Host health stats (`host_stats.json`)

Stored at `${CMIPGET_CACHE_DIR:-~/.cache/cmipget}/host_stats.json`, recording success counts, failure streaks, and EWMA speeds so faster, healthy hosts are tried first on later runs.

### 5.4 Proxies and credential handling in background jobs

Supports `http://`, `https://`, `socks5://`, and `socks5h://` via `--proxy`. When starting `--background` jobs, any proxy URL (with embedded credentials if present) is omitted from persisted `config.json` and passed to the worker solely through `CMIPGET_WORKER_PROXY`.

### 5.5 Segmented Range downloads

Many ESGF servers honor `Range: bytes=...` (`206 Partial Content`) even when they omit `Accept-Ranges: bytes` from headers. With `--segmented`, files at or above `--segment-min-mb` (default `32` MB) are probed with `Range: bytes=0-0` first; if `206` matches the expected size, `--segments` (default `4`) parallel workers fill the target file, falling back to single-stream download on error.

## 6. Python SDK

`CMIPClient` supports `async with CMIPClient(...)` and blocking `*_sync(...)` wrappers.

### 6.1 Sync workflow

```python
from cmipget import CMIPClient, DownloadConfig, Query

client = CMIPClient(
    node="auto",
    local_roots=["/public/cmip_pool"],
    mirrors=["fallback:http://10.10.0.5/cmip-mirror/"],
)

terms = client.resolve_terms_sync(["surface air temperature", "ssp585"], project="cmip7")
facets = client.facets_sync(project="cmip7", fields=["source_id", "experiment_id"])

query = Query(
    project="cmip7",
    source_id=["ACCESS-ESM1-6"],
    experiment_id=["historical"],
    variable_id=["tas"],
    frequency=["mon"],
    years="2000-2014",
    one_member=True,
)
plan = client.plan_sync(query, output_dir="./cmip_data", layout="compact", max_total_gb=10.0)

report = client.download_sync(
    plan,
    config=DownloadConfig(concurrency=4, segmented=True, segment_count=4),
)
verify_res = client.verify("./cmip_data")
audit_res = client.audit_sync("./cmip_data")
client.export(plan, fmt="aria2c", output_path="./cmip_data/files.aria2")
```

### 6.2 Async with progress callback and `PostProcessor`

```python
import asyncio
from pathlib import Path
from cmipget import CMIPClient, DownloadConfig, PlannedFile, Query


class PrintHook:
    async def process(self, file_path: Path, item: PlannedFile) -> Path:
        print(f"Verified: {file_path.name} ({file_path.stat().st_size} B)")
        return file_path


async def run() -> None:
    async with CMIPClient(timeout=30.0) as client:
        plan = await client.plan(
            Query(
                project="cmip6",
                experiment_id=["historical"],
                variable_id=["tos"],
                table_id=["Omon"],
                one_member=True,
            ),
            output_dir="./cmip6_tos",
        )
        await client.download(
            plan,
            config=DownloadConfig(segmented=True),
            post_processor=PrintHook(),
            on_progress=lambda name, done, total: None,
        )


asyncio.run(run())
```

### 6.3 Background jobs and cloud Zarr from Python

```python
job = client.start_job(plan, config=DownloadConfig(segmented=True))
status = client.get_job(job.job_id)
all_jobs = client.list_jobs()

cloud_res = client.search_cloud_sync(
    Query(
        project="cmip6",
        source_id=["CanESM5"],
        experiment_id=["historical"],
        variable_id=["tos"],
        table_id=["Omon"],
    ),
    provider="gcs",
)
if cloud_res.stores:
    out_meta = client.download_cloud_store_sync(
        cloud_res.stores[0], output_dir="./cloud_out", years="2000-2014"
    )
    print(out_meta["dest_path"])
```

## 7. Environment variables and config files

| Name | Default | Purpose |
|---|---|---|
| `CMIPGET_CACHE_DIR` | `~/.cache/cmipget` | Holds `host_stats.json` and cached Pangeo Zarr CSV catalogs |
| `CMIPGET_MIRRORS` | Unset | Comma or newline separated mirror specs (overridden by `--mirror` and explicit config path) |
| `${XDG_CONFIG_HOME:-~/.config}/cmipget/mirrors.toml` | `~/.config/cmipget/mirrors.toml` | Default user TOML file (`[[mirrors]]` entries) |
| `CMIPGET_LOCAL_ROOTS` | Unset | Read-only shared CMIP paths (`:` on POSIX, `;` on Windows) |
| `CMIPGET_JOBS_DIR` | `~/.cmipget/jobs` | Background job state, locks, logs, and reports |
| `CMIPGET_WORKER_PROXY` | Internal | Env var used to pass proxy URLs to detached workers without saving them to disk |

## 8. Troubleshooting FAQ

1. Zero datasets matched (`total_matched == 0`):
   Check whether CMIP6 flags (`-t Amon`, `-e ssp245`) were passed under the default `-p cmip7`. Run `cmipget check` and `cmipget facets -p cmip7` first, or widen `-yr`.

2. Stopped by the `10 GB` limit (`confirmation_required`):
   After confirming the size, pass `--yes` or increase `--max-gb` (or `confirm_large=True` in MCP). Add `--background --segmented` for large batches.

3. Slow or stalled ESGF servers:
   Connections that stay below `20 KB/s` for `30 s` abort automatically, downgrade the host score in `host_stats.json`, and fail over to the next replica (including checksum-verified CMIP6 Solr fallback). Pass `--segmented` for files >= 32 MB or try `--node east`.

4. `verify` refuses a `local_pool` record:
   Pass the same `--local-root` paths (or set `CMIPGET_LOCAL_ROOTS`) used during planning so `verify` is permitted to read outside `output_dir`.

5. A `--probe-missing` file has `sha256: null` and `audit` status `unindexed`:
   Probed files come from THREDDS `catalog.xml` or time-gap probes not yet present in ESGF-NG STAC, so no official checksum exists yet. Run `cmipget audit` again once indexed.

6. `cmipget cloud download` fails with missing dependencies:
   Install `pip install "cmipget[cloud]"`. Pass `--proxy` if GCS or AWS requires an HTTP/SOCKS proxy in your environment.
