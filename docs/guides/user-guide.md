# cmipget user guide

Other guides: [Project README](../../README.md) · [Copy-paste prompts](../agents/prompts.md) · [Agent & MCP guide](../agents/agent-guide.md) · [中文手册](user-guide_zh.md)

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

`cmipget` is a pure Python package (`py3-none-any`, `requires-python = ">=3.10"`). It needs no Rust or C compiler. Conda/Mamba users can also create an environment from [`environment.yml`](../../environment.yml).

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

`cmipget` queries the ESGF-NG STAC APIs (`discovery.west.esgf.io` and `discovery.east.esgf.io`). It defaults to `cmip7`, supports `-p cmip6`, and can search both with `-p all`. See [cmip7-vs-cmip6.md](../../skills/cmipget-agent/references/cmip7-vs-cmip6.md) for the quick lookup table.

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
- `--max-gb` and `--yes`: blocks transfers of unknown size or larger than `--max-gb` (default `10.0` GiB) unless `--yes` is passed, returning `status="confirmation_required"` in `--json`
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

CMIP6 queries with both a model and a variable fall back to Solr on empty or failed STAC searches. Use `--solr-search` to include Solr even when STAC returns results. If STAC cannot establish a CMIP6 version, audit checks the full series ID in Solr. The same version requires a matching filename and any SHA-256 recorded in the manifest. Missing index entries do not imply retraction.

### 3.8 `cmipget cite` and `cmipget reproduce`: paper citations and deterministic lockfiles

Export BibTeX, Markdown, or CSV citations and a SHA-256-pinned `cmipget.lock` from a verified download directory, then resolve live ESGF replicas matching the exact locked versions and digests into a safe plan:

```bash
cmipget cite ./cmip_data --format bibtex --lock ./cmipget.lock
cmipget cite ./cmip_data --format markdown -o ./citations.md
cmipget reproduce ./cmipget.lock -o ./repro_data --json
```

### 3.9 `cmipget export`: external transfer lists

```bash
cmipget export --format aria2c --out-file cmip.aria2 -p cmip7 -e historical -v tas -f mon --one-member
```

Supported formats: `urls`, `aria2c`, `wget` (atomic `.part` transfer and portable SHA-256 verification), `globus`, `opendap`, `kerchunk`.

### 3.10 `cmipget cloud`: third-party Pangeo GCS / AWS CMIP6 Zarr mirrors

```bash
cmipget cloud search -v tos -e historical -t Omon --one-member --provider all
cmipget cloud download -v tos -e historical -t Omon -m CanESM5 -yr 2000-2014 --provider gcs --max-stores 1 -o ./cmip_data
```

Cloud Zarr mirrors cover CMIP6 only, are not bit-identical to ESGF NetCDF binaries, and carry no ESGF SHA-256 (`source="cloud_zarr_gcs"` or `"cloud_zarr_aws"`). `cloud download` caps each call at `--max-stores 5` unless `--yes` or a higher limit is passed. Use `--refresh` to update the cached catalog index.

### 3.11 `cmipget mcp` and `cmipget skill`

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

For new segmented transfers of at least 32 MiB with SHA-256 verification, workers write to separate regions of one `.part.ranges` file. Its apparent size includes unfinished regions. Keep the adjacent `.part.ranges.map` to resume. Changing the worker count keeps the saved boundaries. If the map is damaged or belongs to another file, move both files aside together before restarting. The downloader verifies the entire file before publishing it. Existing `.seg` files still use the merge path.

With checksum verification enabled, single-stream downloads reread the saved file and verify its published SHA-256 before committing it. Run `cmipget verify OUTPUT --json` to reread the saved files independently.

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
            on_progress=lambda completed, files, done, total, name: None,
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
| `CMIPGET_ALLOWED_ROOTS` | Unset | Optional directory allowlist (`:` on POSIX, `;` on Windows) restricting paths accessed by MCP tools |
| `CMIPGET_ALLOW_FAKE_IP` | Unset | Set to `1` to allow RFC 2544 (`198.18.0.0/15`) DNS responses when running behind a TUN fake-IP proxy (or pass `--proxy`) |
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


## Recovery and local verification

Install the checkout with `pip install -e '.[science]'` for optional NetCDF support. Use a separate output directory per campaign. Each download records its queue under `CMIPGET_JOBS_DIR`, by default in `~/.cmipget/jobs/.transfers/<directory hash>/`. Keep `queue.sqlite` private because it can contain signed URLs. The event log is `events.jsonl`. Recovery requires the same account, jobs directory and output path. A copied manifest alone cannot restore the queue.

CLI background transfers and MCP `start_download_job` enable segmentation and five delayed recovery rounds by default. Foreground and SDK calls default to zero extra rounds. Set `--recovery-rounds` or `DownloadConfig(recovery_rounds=5)` to change this. The delays are 1, 5, 25, 125 and 360 minutes, subject to longer Retry-After values. Waiting files release their slots. Use `--no-segmented` to disable segmentation. Workers claim blocks of roughly 64 MiB or smaller and reuse existing segment boundaries. Each plan shares a per-host limit starting at four connections, increasing on success and halving on network errors up to a ceiling of 16.

```bash
cmipget dashboard ./cmip_data --json
cmipget dashboard ./cmip_data --html progress.html
cmipget dashboard ./cmip_data --port 8765
cmipget repair ./cmip_data --dry-run --json
cmipget repair ./cmip_data --background --json
cmipget verify ./cmip_data --level scientific --json
cmipget audit ./cmip_data --scientific --html audit.html
```

The live page binds to 127.0.0.1 and refreshes every three seconds. Exports require a new file. Network rates count payload written to disk over full 5-minute, 1-hour and 24-hour windows. Completion rates exclude inherited bytes. Reuse and wasted bytes are estimates based on received bytes versus file size and can undercount when both occur together.

After an interruption, `repair --dry-run` estimates transfers from file sizes. The `CHECKSUMS_DEFERRED` notice means the estimate can grow. The background worker checks available hashes and checks disk and volume limits again before transferring anything. If the job reports `confirmation_required`, review the new volume before approving it.

Range resume and segmentation require a published SHA-256 and enabled checksum verification. Otherwise retries restart from byte zero. Processed outputs are checked against their final hash. Recover a damaged output manually with the original processor. For a pending external check, pass the trusted command again with `repair --validate-cmd` or supply a Python validator. A NetCDF check cannot clear it. Read-only local pools are excluded. Check disk space, candidates and volume first. Over 10 GiB or unknown sizes require confirmation and `--yes`. Repair never replays external commands. Restart repair manually after a reboot.

Only a matching SHA-256 counts toward `ok`. Check `no_checksum`, `size_ok` (size-only checks), and `failed` separately. `checks_pending` counts unresolved readability checks and can overlap with successful checksum checks. Files reused in place without a matching prior record appear as `local_reuse` with unknown host and acquisition time.

Before repairing jobs that reused shared files, set `CMIPGET_LOCAL_ROOTS` to the approved directories. If a shared file disappears or changes, make a new plan. Only one transfer can write to an output directory at a time, even across different job stores.

`verify --level` accepts `size`, `checksum` (default), `readable` and `scientific`. Missing readers and validation timeouts leave files intact with `CHECK_PENDING`. Scientific audits compare observed models and experiments, sample variable endpoints, identify CF coordinates, and check daily, monthly and annual time axes including transitions from `historical` to `ssp*` or `scen7-*`, and from `esm-hist` to `esm-scen7-*`. Mixed grids and members require review. Unknown cadence, omitted models and expected outer dates require comparison with the original plan. Plain `audit` still checks online retractions and superseding versions.

## Batch planning and reconciliation

Use a UTF-8 CSV with one selection per row. Required columns are `model,experiment,variable,frequency`. Optional columns are `project,member,grid,years`. Project defaults to the CLI selection (CMIP7 by default). Years select overlapping files.

```csv
project,model,experiment,variable,frequency,member,grid,years
cmip6,CanESM5,historical,sos,day,r1i1p1f1,gn,2011-2014
cmip6,CanESM5,ssp245,sos,day,r1i1p1f1,gn,2015-2020
```

```bash
cmipget plan --requirements needs.csv -o data --json > plan.json
cmipget export --requirements needs.csv -o data --format idm --out-file links.txt --batch-size 100 --json
cmipget download --requirements needs.csv -o data --background --json
cmipget reconcile data samples --plan plan.json --scientific --json
```

Inspect the plan first, then choose export or download. Both repeat discovery. For separate sample and main manifests, reconcile all directories together. Repeat `--plan` for multiple frozen plans. Planned filenames must be unique and have SHA-256. Only listed entries are checked.

Review `coverage` for selected members, grids, counts and known bytes. Overlapping rows count separately. Use plan totals for deduplicated sizes. Empty rows trigger another search including Solr for CMIP6. Resolve `zero`, `error` and `ambiguous` rows before downloading or exporting. Discovery statistics describe the current search. Download health reflects past transfers. Unknown hosts have no history.

CSV exports contain URL, SHA-256, size and path. Import IDM batches as plain URL text with up to 100 links per numbered file. Keep the accompanying CSV for verification. Existing batch files are never overwritten.

Job JSON includes runtime, authorization scope and handoff commands. Session bytes and average bytes per second count payload received since worker startup including retries. Accounted progress includes existing files. Inspect failed processes and filesystem hangs separately before repair.

## Frozen plans and download center

Run `cmipget dashboard ./cmip_data` and open the full private terminal link. A directory argument scopes both new downloads and visible jobs. Without one, plans use `./cmip_data` and the workspace lists all job directories.

1. In New download, search by model, experiment, variable and years. Searching prepares a plan only. Narrow broad queries to stay within the default 50-dataset limit.
2. Review files, members, grids and disk space in Review files. Resolve ambiguity before approval. Transfers above 10 GiB or with unknown sizes require an extra confirmation. Approve, then start the job separately. Refreshing the same tab restores the last plan. Search again after restarting the server.
3. Use Active → Details to monitor one job. The chart and file list cover the whole directory. Advanced details provides mirrors, segments, events, priority and snapshot export. Retry failed or cancelled jobs under Issues & cancelled.
4. Select a directory under Completed → Local data to verify checksums or check versions online. Audit and Reports on the same page export HTML.
4. Settings checks endpoints and disk space. Saved transfer preferences also apply to future `cmipget run` invocations without an explicit config.

```bash
cmipget plan create --requirements needs.csv -o data --json
cmipget plan inspect ID --json
cmipget doctor --plan-id ID --json
cmipget plan approve ID --json
cmipget run ID --json
cmipget dashboard
cmipget report data --plan-id ID --format html -o acquisition.html
```

Use the returned 64-character digest for ID. Review scope, members, space, routes and warnings before approval. For approved volumes above the limit or unknown sizes add `--yes` to approve. Run checks the plan and storage again and uses only frozen candidates. Create another plan if links expire. The original plan and download commands still perform separate searches.

- Doctor checks STAC, Solr and one Range sample per data host. Use `--offline` to skip network checks. Failed endpoints and redirects produce review findings. Compare historical route estimates with ROUTE events.
- Dashboard lists all jobs by default. Supply a directory to restrict the view. Open the full loopback URL printed by the server. Keep its temporary control key private. Use same-port SSH forwarding for remote hosts. The browser reconnects and displays up to 1000 recent events. File and speed details reflect the whole output directory.
- Use `cmipget jobs pause JOB`, wait for paused, then use `jobs resume JOB`. Pause requires a live worker. Use `jobs retry JOB` for a new attempt after cancellation or failure. Re-supply external validators and proxies separately. Files without reliable checksums restart from zero.
- Set `cmipget jobs priority JOB high` to defer new files in lower priority jobs. Levels are low, normal and high. Existing transfers continue. Set `CMIPGET_KEEP_AWAKE=0` to disable best-effort background sleep inhibition.
- Export defaults with `cmipget config export settings.json`, edit and use `cmipget config import settings.json` or override once with `run ID --config settings.json`. These settings apply to run. Proxy credentials, external commands and checksum overrides are excluded.
- Invalid staged payloads and reasons occupy disk space under `.cmipget/quarantine/`. Review evidence before cleanup. Reports reread files and support markdown, html and `--json`. Metadata availability depends on the source. Replaying a local plan requires its approved copy in the same jobs store.

## Background transfers and reports

Use `cmipget download --rate-limit-kib 8192` with your usual selection to cap all streams in one job at about 8 MiB/s. Zero disables pacing. Each job has its own cap. The dashboard can pause or resume jobs in bulk and apply saved concurrency and bandwidth settings to running and queued jobs. Applying settings reopens transfers and rechecks files. Servers without range support may resend data.

Background transfers wait at 100 MiB of remaining space. Merging requires free space for the complete file plus that reserve. Segments survive a low-space interruption. Restarting a job or changing limits respects outstanding Retry-After deadlines. The supervisor restarts a crashed child up to three times after 1, 2 and 4 seconds. Cancellation, reported failures, loss of the supervisor and machine reboots are outside this mechanism. Network recovery is bounded by `--recovery-rounds`. Check `restarts`, `waiting_for` and `runtime` in job status and `streams` and `errors` in diagnostics.

```bash
cmipget report ./cmip_data --plan-id PLAN_ID --format html -o coverage.html
cmipget report ./cmip_data --plan-id PLAN_ID --format json -o coverage.json
cmipget report ./cmip_data --format csv -o files.csv
```

Supply a frozen plan for the same directory. HTML and JSON group expected, verified and missing files by model, experiment, variable, member and grid. CSV lists one file per row. Use `dataset_references` to look up the dataset, version and available PID. Confirm authors, required acknowledgements and DOIs with the data provider before publication.

The dashboard reports on the directory by default. Select an approved plan to compare coverage against its requested files and experiments.

### Transfers and job controls

- Exported wget scripts resume only with a published SHA-256 and retry once from scratch after a mismatch. Without a digest they download to a fresh temporary file, preserve existing partials and check the byte count if supplied. Size alone cannot establish content integrity.
- With `--probe-missing`, THREDDS catalogs over 2 MiB produce a notice. Unindexed files may be missing.
- Use `--plan-sha256` with jobs pause, resume, retry, priority or cancel. Supply `authorization.plan_sha256` from the reviewed `jobs status JOB --json` response to reject a changed plan. By default the CLI reads the current digest. Legacy jobs without one retain direct controls.
- Use `--json` with doctor and reconcile for machine-readable output. MCP config prints formatted JSON by default and compact JSON with the flag.

For CMIP6 exports use `cmipget export -p cmip6 -v tas --solr-search --format urls` or pass `solr_search=true` to the MCP tool `export_download_list`.

## Adoption, coverage and completion callbacks

Run `cmipget adopt DIR --checksums` after transfers finish. Existing sizes and digests must match. A conflict leaves the manifest unchanged. Local files with the same name in different directories keep separate paths. A URL that could match several paths requires a narrower directory. New adoption records use `checksum_origin` to distinguish `local` digests from `url_list` digests. A local hash provides a baseline for later checks but cannot establish that the original download was correct.

For a CSV row with `years`, inspect `covered_years`, `requested_years`, `year_coverage` (0–1), `missing_year_ranges` (inclusive) and `unknown_year_files`. Overlapping years count once. A known gap gives `partial`. Uncertain coverage gives `unknown`. Both block approval, export and download. Inspect the NetCDF time axis separately for missing months or days.

An approved frozen plan rechecks available space on submission and worker startup. Its ID stays unchanged. Python `on_file_complete` notifications may arrive in batches after the manifest is saved. Use `on_progress` for live updates.
