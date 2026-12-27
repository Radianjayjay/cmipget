<h1 align="center">
  <img src="https://raw.githubusercontent.com/Radianjayjay/cmipget/main/docs/figures/cmipget.png" width="96" height="96" alt=""><br>
  cmipget
</h1>

<p align="center">Find CMIP7 and CMIP6 data, review transfer size and disk space, and verify every NetCDF file.</p>

<p align="center">
  <a href="https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html"><img src="https://raw.githubusercontent.com/Radianjayjay/cmipget/main/docs/figures/overview-en.svg" alt="Project Overview & Benchmarks" width="136" height="40"></a>
  &nbsp;
  <a href="https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=en"><img src="https://raw.githubusercontent.com/Radianjayjay/cmipget/main/docs/figures/demo-en.svg" alt="Download Center Demo" width="152" height="40"></a>
</p>

<p align="center">
  <a href="https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/cmipget/"><img alt="PyPI" src="https://img.shields.io/badge/PyPI-cmipget-blue.svg"></a>
  <a href="https://doi.org/10.5281/zenodo.24618867"><img alt="DOI" src="https://zenodo.org/badge/DOI/10.5281/zenodo.24618867.svg"></a>
  <a href="https://pypi.org/project/cmipget/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/cmipget.svg"></a>
  <a href="LICENSE"><img alt="License: MITNC" src="https://img.shields.io/badge/License-MITNC-blue.svg"></a>
</p>

<p align="center">
  <a href="https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=en">Download center demo</a> ·
  <a href="docs/guides/user-guide.md">User guide</a> ·
  <a href="docs/agents/agent-guide.md">Agent &amp; MCP</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="README_zh.md">简体中文</a>
</p>

<p align="center">
  <a href="https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html">
    <img src="https://raw.githubusercontent.com/Radianjayjay/cmipget/main/docs/figures/hero-overview-en.png" alt="cmipget: CMIP6 Oday tos 2,031-file convergence curve and ESGF-NG federated transfer pipeline" width="100%">
  </a>
</p>

<a id="benchmarks-and-validation"></a>

## Transfer efficiency &amp; field validation

**Direct-write segmented downloads cut elapsed time by 58.7%, CPU time by 81.0%, and disk writes by 49.9%**, while still rereading every finished file to verify SHA-256 on disk. In a real 2,031-file (1.838 TB) CMIP6 daily SST (`Oday/tos`) download across 26 models and four experiments, `cmipget` picked up the remaining 502 files (1.465 TB) and finished with every file verified.

<p align="center">
  <img src="https://raw.githubusercontent.com/Radianjayjay/cmipget/main/docs/figures/performance-en.svg" alt="On Linux, direct-write segmented download runs in 0.766 s with 0.305 s CPU and 67.4 MB written versus 1.856 s, 1.602 s CPU and 134.6 MB written for legacy merge; batched single-stream runs in 0.851 s and 0.308 s CPU versus 1.386 s and 0.815 s CPU">
</p>

The chart compares medians of five alternating Linux runs per mode on a 64 MiB verified transfer (four workers in segmented mode). Both modes reread the completed file on disk to verify SHA-256.

<details>
<summary>Full benchmark table, live ESGF validation, 10,000-file stress queue and reproduction commands</summary>

**Process resources on Linux** · 64 MiB verified transfer, 16 KiB chunks via HTTPX MockTransport, full SHA-256 disk re-read. See [benchmark notes](docs/benchmarks/README.md).

| Mode | Engine | Elapsed (s) | CPU (s) | Peak RSS (KiB) | Written bytes | Write calls |
|---|---|---:|---:|---:|---:|---:|
| Segmented (4 workers) | Direct-write | **0.766** | **0.305** | 60,512 | **67,374,869** | **196** |
| Segmented (4 workers) | Legacy merge | 1.856 | 1.602 | 57,940 | 134,578,593 | 760 |
| Single-stream | Batched | **0.851** | **0.308** | 57,336 | **67,308,842** | **160** |
| Single-stream | Legacy | 1.386 | 0.815 | 57,740 | 67,321,409 | 618 |

```bash
python -m scripts.benchmark.bench_resources
python -m scripts.benchmark.bench_resources --segmented
```

**Live ESGF validation and 48-hour soak.** Isolated-wheel runs against live CMIP7 (`ACCESS-ESM1-6` via STAC) and CMIP6 (`ACCESS-CM2` via Solr fallback) passed SHA-256 checks, scientific timeline audits, and end-to-end `cite` to `cmipget.lock` to `reproduce` lockfile replay. Pausing a segmented transfer reused **21,853,360 bytes** with zero wasted bytes, and repeat runs transferred zero additional bytes. A 48-hour live soak across NCI, CEDA, DKRZ, and ORNL finished with **0 worker crashes** and **0 corrupt writes**. See [validation records](docs/validation/).

**Automated tests and 10,000-file stress queue.** The suite covers **353 offline tests plus a live ESGF integration test**, including Z3 SMT invariant proofs, Hypothesis property tests, stateful recovery checks, and strict-CSP Chromium checks. In the 10,000-file stress test (simulated HTTP to real disk at 16 concurrency), all **10,000/10,000** files passed SHA-256 checks with zero failures, and a second run skipped every file without making any network requests.

[Interactive 2,031-file repair replay and ORNL concurrency probe](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html#replay)

</details>

<a id="quick-start"></a>

## Quick start

| I want to… | Start here |
|---|---|
| Preview the download center without installing anything | [Open the interactive download center demo](https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=en) |
| Search, plan and monitor downloads in my browser | [Launch the local web dashboard](#web-download-center) |
| Plan and verify CMIP7 / CMIP6 transfers in the terminal | [Plan a download in the terminal](#plan-a-download-in-the-terminal) |
| Integrate planning into Python scripts or notebooks | [Python SDK](#python-sdk) |
| Delegate data discovery and downloads to an AI assistant | [Copy a prompt or connect Skill / MCP](#ai) |
| Resume an interrupted job or plan from a CSV | [Advanced workflows](#advanced-workflows) |

<a id="web-download-center"></a>

### Web download center

Requires Python 3.10+. Use a virtual environment (or create a Conda/Mamba environment from [`environment.yml`](environment.yml)). The `science` extra enables NetCDF scientific audits.

```bash
# Install the published release
python -m pip install "cmipget[science]"
# Or install from source at the repository root
# python -m pip install ".[science]"
cmipget --version
cmipget dashboard ./cmip_data
```

Open the full URL printed in the terminal, and keep it private because it carries a local control key. Open **New download**, check the coverage matrix and free disk space, approve the plan, and start the transfer. Check live speed and segments under **Active → Details**, retry under **Issues &amp; cancelled**, and run SHA-256 checks or HTML reports under **Completed**.

<a id="plan-a-download-in-the-terminal"></a>

### Plan a download in the terminal

Find monthly near-surface air temperature (`tas`) for CMIP7 `ACCESS-ESM1-6`. Year filters select overlapping files; each selected file downloads in full.

```bash
cmipget plan create -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon \
  -b tavg-h2m-hxy-u --one-member -yr 2000-2014 -o ./cmip_data --json
```

Inspect `coverage`, `bytes_to_download`, `disk_ok`, `warnings`, `notices` and `hints`. Replace `PLAN_ID` with the returned `plan_id`. Pass `--yes` to `plan approve` only after explicitly accepting a transfer above the limit (10 GiB by default) or of unknown size.

```bash
cmipget plan inspect PLAN_ID --json
cmipget plan approve PLAN_ID --json
cmipget run PLAN_ID --json
```

Replace `JOB_ID` with `job.job_id`. After the background worker finishes, verify checksums and NetCDF timelines:

```bash
cmipget jobs status JOB_ID --json
cmipget verify ./cmip_data --json
cmipget audit ./cmip_data --scientific --json
```

<a id="python-sdk"></a>

### Python SDK

```python
from cmipget import CMIPClient, Query

query = Query(
    project="cmip6",
    source_id=["ACCESS-CM2"],
    experiment_id=["historical"],
    table_id=["Amon"],
    variable_id=["tas"],
    one_member=True,
)
plan = CMIPClient().plan_sync(query, output_dir="./cmip_data", max_total_gb=10)
print(plan.files_to_download, plan.bytes_to_download, plan.disk_ok, plan.exceeds_limit)
print(plan.warnings, plan.notices, plan.hints)
```

<a id="ai"></a>

### AI assistants

Copy one prompt into Codex, Cursor, or another MCP / Skill-capable assistant.

**Plan before downloading (CMIP6)**

```text
Use cmipget (https://github.com/Radianjayjay/cmipget) to plan CMIP6 ACCESS-CM2 historical Amon tas with one member per model.
Report actual years, file count, size and free disk space. Wait for approval.
```

**Multi-model discovery (CMIP7)**

```text
Use cmipget (https://github.com/Radianjayjay/cmipget) to search CMIP7 historical monthly tas (branding tavg-h2m-hxy-u)
for 2000-2014 with --one-member. Summarize available models, member IDs and
estimated disk usage before creating a plan.
```

**Repair and verify an existing directory**

```text
Use cmipget (https://github.com/Radianjayjay/cmipget) to check cmipget jobs list and run a dry-run repair on ./cmip_data.
Report any incomplete files, hash mismatches, or year gaps before retrying.
```

<details>
<summary>Optional setup · Bundled Agent Skill and local MCP server (24 tools)</summary>

Shell agents can install the [bundled Skill](skills/cmipget-agent/SKILL.md). For an MCP client, print the server configuration bound to this Python environment:

```bash
cmipget skill install --target agents
cmipget mcp config --command python --json
```

MCP exposes 24 tools (including `search_cloud_mirrors`, `manage_catalog`, `prune_jobs`, `adopt_local_files`, `generate_citations`, and `reproduce_lockfile`) and the `download_cmip_data` prompt. Use the same host and job directory for CLI approval and MCP execution. See the [agent guide](docs/agents/agent-guide.md) and [example prompts](docs/agents/prompts.md).

</details>

## Choosing a workflow

| Need | Recommended mode |
|---|---|
| Interactive search, visual progress &amp; HTML reports | `cmipget dashboard ./cmip_data` |
| Large multi-GB files over slow per-connection ESGF nodes | Segmented direct-write (`--segmented`; enabled by default for background jobs, `--segment-min-mb` sets the per-file threshold) |
| Thousands of small files or servers rejecting HTTP Range | Single-stream batched transfer (automatic fallback) |
| Reproducible multi-experiment ensembles from a table | `cmipget plan create --requirements needs.csv` |
| Offline queries, WCRP CV sync &amp; new-release alerts | `cmipget catalog` (`offline`, `sync-cv`, `subscribe`, `check-subscriptions`) |
| Diagnose slow or failing ESGF mirrors before downloading | `cmipget doctor --json` (layered search / catalog / file checks) |
| Fast cloud subsetting without ESGF HTTP queues | Pangeo Zarr export (`cmipget cloud download`, needs `[cloud]`) |
| Paper citations &amp; deterministic data lockfiles | `cmipget cite` / `cmipget reproduce` (`cmipget.lock`) |
| External download managers on desktop or HPC | `cmipget export` (`aria2c`, `IDM`, `wget`) |

<a id="advanced-workflows"></a>

## Advanced workflows

<details>
<summary>Plan multiple experiments from a CSV requirements table</summary>

```bash
cmipget plan create --requirements needs.csv -o ./cmip_data --json
cmipget plan inspect PLAN_ID --json
cmipget plan approve PLAN_ID --json
cmipget run PLAN_ID --json
```

</details>

<details>
<summary>Resume interrupted work, inspect integrity, and prune old jobs</summary>

```bash
cmipget jobs list --json
cmipget repair ./cmip_data --dry-run --json
cmipget verify ./cmip_data --json
cmipget jobs prune --dry-run --json
```

</details>

<details>
<summary>Offline catalog queries, WCRP CV sync, and new-release alerts</summary>

Queries are cached locally (6-hour TTL with stale fallback on outages). Sync WCRP controlled vocabularies, query cached snapshots offline, or subscribe to notify-only release alerts (never auto-downloads):

```bash
cmipget catalog sync-cv --json
cmipget catalog offline -p cmip7 -e historical -v tas --json
cmipget catalog subscribe cmip7-tas -p cmip7 -e historical -v tas --json
cmipget catalog check-subscriptions --json
```

</details>

<details>
<summary>Layered ESGF node diagnostics</summary>

Separately test search endpoints (STAC/Solr), THREDDS catalog XML, and file-range downloads (`Range: bytes=0-0`):

```bash
cmipget doctor --json
```

</details>

<details>
<summary>Generate paper citations and deterministic data lockfiles</summary>

Export BibTeX/Markdown/CSV data citations and a SHA-256-pinned `cmipget.lock` from a verified download directory so others can reproduce the exact files:

```bash
cmipget cite ./cmip_data --format bibtex --lock ./cmipget.lock
cmipget reproduce ./cmipget.lock -o ./repro_data --json
```

</details>

<details>
<summary>Export NetCDF from Pangeo / cloud Zarr mirrors</summary>

Install the `cloud` extra (`pip install "cmipget[cloud]"`), search available stores, and export directly to NetCDF:

```bash
cmipget cloud search -p cmip6 -e historical -v tos -t Oday --json
cmipget cloud download -p cmip6 -m ACCESS-CM2 -e historical -v tas -t Amon -o ./cmip_data --json
```

</details>

## Core capabilities

- **Discovery and local catalog cache.** Queries ESGF-NG STAC and falls back to Solr for CMIP6 when needed. Also includes SQLite-indexed cloud Zarr search, a 6-hour local cache with stale fallback during outages, WCRP controlled-vocabulary sync, offline snapshot search, and notify-only release alerts ([CMIP7 vs CMIP6 reference](skills/cmipget-agent/references/cmip7-vs-cmip6.md)).
- **Plan-first execution and diagnostics.** Freezes manifests, checks disk space and size limits (10 GiB by default), and asks for explicit approval before multi-GB transfers. `cmipget doctor` tests ESGF search, THREDDS catalogs, and file reads separately.
- **Direct-write transfer engine.** Writes segmented HTTP Range blocks straight into the target file to avoid merge write amplification, and keeps contiguous prefixes when falling back to single-stream or changing segment count. After HTTP 429 or 503 rate limits, a single probe tests recovery without burning queued retry budgets. Transport-layer DNS pinning blocks SSRF, and finished files are reread on disk for SHA-256 verification.
- **Verification, audit, and citations.** Checks SHA-256 against manifests, inspects NetCDF timelines for missing years or mixed grids, cleans up finished job artifacts, exports HTML/JSON/CSV reports, and generates BibTeX citations plus deterministic `cmipget.lock` files.

**Documentation**: [Project Overview](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html) · [Download Center Demo](https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=en) · [User Guide](docs/guides/user-guide.md) · [Agent &amp; MCP Guide](docs/agents/agent-guide.md) · [Architecture](docs/development/architecture.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

---

## Citation

If you use `cmipget` in research, please cite this software (metadata in [CITATION.cff](CITATION.cff)):

> Ren, J. (2026). *cmipget: Agent-ready CMIP7 and CMIP6 climate model data downloader* [Computer software]. [Zenodo](https://doi.org/10.5281/zenodo.24618867)

```bibtex
@software{cmipget,
  author    = {Ren, Jie},
  title     = {cmipget: Agent-ready CMIP7 and CMIP6 climate model data downloader},
  year      = {2026},
  publisher = {Zenodo},
  doi       = {10.5281/zenodo.24618867},
  url       = {https://github.com/Radianjayjay/cmipget}
}
```

<details>
<summary>Author &amp; contact</summary>

- **Author**: Jie Ren, South China Sea Institute of Oceanology, Chinese Academy of Sciences / University of Chinese Academy of Sciences.
- **Email**: `renjie22@mails.ucas.ac.cn`
- **ORCID**: [0009-0000-2806-6771](https://orcid.org/0009-0000-2806-6771) · **ResearchGate**: [Jie Ren](https://www.researchgate.net/profile/Jie-Ren-126)

</details>

<p align="center">
  <a href="https://github.com/Radianjayjay/cmipget">
    <img src="https://raw.githubusercontent.com/Radianjayjay/cmipget/main/docs/figures/star-wave-en.svg" width="560" alt="Star cmipget on GitHub">
  </a>
</p>

## License

[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE). Section 2 excludes Anthropic and related parties and describes the rights of independent users. Downloaded climate data retains its own license.

<details>
<summary>Agent Guide · Compact operational contract for coding &amp; research agents</summary>

1. **Plan before downloading**: Always inspect `plan --json` (`bytes_to_download`, `disk_ok`, `exceeds_limit`, `warnings`, `notices`, `hints`) before starting any transfer.
2. **Respect approval &amp; safety guards**: Honor `confirmation_required` and `insufficient_disk_space`; ask the user before downloading over 10 GiB or resolving ambiguous variants/grids.
3. **Run multi-GB transfers in background**: Use `start_download_job` (MCP) or `--background` (CLI), monitor status, and always run `verify --json` (and `audit --scientific --json` when `science` is installed) afterward.
4. **Canonical full workflow**: Follow [`skills/cmipget-agent/SKILL.md`](skills/cmipget-agent/SKILL.md) and [`docs/agents/agent-guide.md`](docs/agents/agent-guide.md).

</details>
