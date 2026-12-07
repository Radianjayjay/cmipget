# cmipget

[![CI](https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml/badge.svg)](https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/cmipget.svg)](https://pypi.org/project/cmipget/)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24618867.svg)](https://doi.org/10.5281/zenodo.24618867)
[![Python](https://img.shields.io/pypi/pyversions/cmipget.svg)](https://pypi.org/project/cmipget/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Live Site](https://img.shields.io/badge/Live_Site-Overview_%26_Benchmarks-0071e3?style=flat)](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html)

`cmipget` searches and downloads CMIP7 and CMIP6 climate model data over the ESGF-NG STAC API (`discovery.west.esgf.io` and `discovery.east.esgf.io`). One Python package provides a Python SDK, CLI, MCP server, and Agent Skill (`cmipget-agent`).

[中文文档 (README_zh.md)](README_zh.md)

## Documentation

| Guide | Audience | Link |
|---|---|---|
| **[Overview & Benchmarks](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html)** | Illustrated workflow, download architecture, live ESGF benchmarks, and copy-paste quickstart (EN / 中文 toggle; download `docs/cmipget_overview.html` for offline use) | [Live page](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html) · [HTML source](https://github.com/Radianjayjay/cmipget/blob/main/docs/cmipget_overview.html) |
| Copy-paste AI prompts (EN / 中文) | Users delegating downloads to AI agents | [docs/prompts.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/prompts.md) |
| User guide (English / 中文) | Researchers and script authors (CLI, SDK, mirrors, pools, FAQ) | [docs/user-guide.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/user-guide.md) · [docs/user-guide_zh.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/user-guide_zh.md) |
| Agent and MCP guide (EN / 中文) | MCP client setup, 12 tools, JSON statuses, timeouts | [docs/agent-guide.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/agent-guide.md) · [docs/agent-guide_zh.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/agent-guide_zh.md) |
| Bundled skill and reference table | Agent workflow and CMIP7 vs CMIP6 IDs | [SKILL.md](https://github.com/Radianjayjay/cmipget/blob/main/skills/cmipget-agent/SKILL.md) · [cmip7-vs-cmip6.md](https://github.com/Radianjayjay/cmipget/blob/main/skills/cmipget-agent/references/cmip7-vs-cmip6.md) |

## Use with AI agents (copy and paste)

Copy any prompt below, edit the `[bracketed]` parts, and send it to Claude Code, Codex, Cursor, Antigravity, or Cherry Studio. Eight full bilingual templates live in [docs/prompts.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/prompts.md).

1. Cold start for CMIP7 or CMIP6 search and download:

```text
Use cmipget (GitHub: https://github.com/Radianjayjay/cmipget , PyPI: cmipget) via MCP tools or `uvx cmipget ... --json` (see `skills/cmipget-agent/SKILL.md` in the repo) to download [monthly tas] for [CMIP7 historical, years 1990-2014] into [./data]:
1. Run `check` and `search --one-member` first without changing my query silently.
2. Run `plan` and show me matched models, file count, total GB, free disk space, and warnings/hints.
3. Wait for my OK before downloading (use `--segmented` for large NetCDF files), then run `verify` and list the saved paths.
```

2. Paired multi-model ensemble with cell measures (`--complete` + `--with-cell-measures`):

```text
Use cmipget to download a matched ensemble into [./data/ensemble] for [project=cmip7, experiments=historical,scen7-m,scen7-h, variables=tos, frequency=mon, realm=ocean, years=1985-2100]. Turn on `--complete`, `--one-member`, and `--with-cell-measures` (`areacello`/`areacella`/`sftof`). Run `plan --json` first so I can review surviving models, dropped series, and total GB (ask before passing `--yes` if over 10 GB), download with `--segmented` (`--background` if multi-GB), and finish with `verify --json`.
```

3. Verify local files and audit for retractions:

```text
Run `cmipget verify [./data] --json` and `cmipget audit [./data] --json` to check checksums, retracted datasets, and newer superseded versions on ESGF-NG, then give me a summary table with re-download commands if anything is outdated or retracted.
```

Terminal agents can run `uvx cmipget ... --json` with no install or install the bundled skill:

```bash
pip install cmipget
cmipget skill install --target agents   # or: claude | codex | cursor | antigravity | custom
```

MCP clients can print the server config with `cmipget mcp config` (see [docs/agent-guide.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/agent-guide.md) for all 12 tools):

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

## Features

- CMIP7 and CMIP6 queries: defaults to `cmip7` (`MIP-DRS7`, `variable_branding_suffix`, `region`), switches to CMIP6 via `-p cmip6` (`table_id`), or searches both with `-p all`.
- Term hints without silent rewrites: flags CMIP6 habits passed to CMIP7 (such as `ssp245` or `Amon`), suggests CMIP7 equivalents (`scen7-m`, `frequency=mon` + `realm=atmos`), and resolves Chinese and English phrases (`地表气温` -> `tas`, `高排放` -> `scen7-h` / `ssp585`).
- Two-stage planning (`plan` then `download`): calculates file count, download GB, free disk space, and flags variant, branding, and grid ambiguities (`--one-member` prefers `r1i1p1f1` or the lowest member). Batches above `10 GB` require confirmation by default.
- Resumable, checksummed transfers: async concurrency, `.part` HTTP Range resume, atomic moves, SHA-256 verification against `file:checksum`, and opt-in multi-segment Range downloads (`--segmented`) for large NetCDF files.
- Fallback hosts and provenance: cross-session host speed tracking (`host_stats.json`), cross-node STAC and checksum-verified CMIP6 Solr fallback (`--solr-fallback`), user mirrors (`--mirror` or `~/.config/cmipget/mirrors.toml`), shared read-only pool reuse (`--local-root`), `--complete` experiment/variable filtering, `--with-cell-measures` (`areacello`/`areacella`), opt-in `--probe-missing` THREDDS/time-gap probing (marked unverified), `cmipget audit` retraction/version checks, and Pangeo GCS/AWS CMIP6 Zarr search and NetCDF4 export (`cmipget cloud`, via `cmipget[cloud]`).
- Portable manifests and exports: directory-locked `manifest.json` using relative paths for `cmipget verify`, detached `--background` jobs, and exports to `urls`, `aria2c`, `wget`, `globus`, `opendap`, and `kerchunk`.

## Installation

```bash
pip install cmipget
# Optional third-party Pangeo GCS/AWS cloud Zarr export:
pip install "cmipget[cloud]"
# Or run without global install:
uvx cmipget --help
```

## CLI quickstart

`cmipget` accepts both long options and `acccmip6`-style short flags (`-m`, `-e`, `-v`, `-f`, `-r`, `-yr`, `-rlzn`), and commands support `--json`:

```bash
# 1. Resolve Chinese/English terms or validate query flags
cmipget check "地表气温" "高排放" -p cmip7

# 2. Explore live models/experiments/variables on ESGF-NG
cmipget facets -p cmip7 -v tas

# 3. Search datasets
cmipget search -p cmip7 -e historical -v tas -f mon --one-member

# 4. Preview download size, disk check, and warnings
cmipget plan -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon -yr 1990-2014

# 5. Download (add --segmented for multi-segment Range on large files)
cmipget download -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon --one-member --segmented

# 6. Background job for multi-GB batches
cmipget download -o ./cmip_data -p cmip6 -e ssp245 -v tas -t Amon --one-member --yes --background
cmipget jobs list

# 7. Verify local files, audit for retractions/updates, and export external lists
cmipget verify ./cmip_data
cmipget audit ./cmip_data
cmipget export --format aria2c --out-file cmip.aria2 -p cmip7 -e historical -v tas -f mon

# 8. Third-party Pangeo GCS/AWS CMIP6 cloud Zarr mirrors
cmipget cloud search -v tos -e historical -t Omon --one-member
cmipget cloud download -v tos -e historical -t Omon -m CanESM5 -yr 2000-2014 --provider gcs --max-stores 1 -o ./cmip_data
```

## Python SDK quickstart

```python
from cmipget import CMIPClient, DownloadConfig, Query

client = CMIPClient()
query = Query(
    project="cmip7",
    source_id=["ACCESS-ESM1-6"],
    experiment_id=["historical"],
    variable_id=["tas"],
    frequency=["mon"],
    years="2000-2014",
    one_member=True,
)

plan = client.plan_sync(query, output_dir="./cmip_data", layout="compact")
print(f"Files: {plan.files_to_download}, Bytes: {plan.bytes_to_download}")

report = client.download_sync(
    plan,
    config=DownloadConfig(concurrency=4, segmented=True, segment_count=4),
)
print(client.verify("./cmip_data"))
```

## Citation

If you use `cmipget` in research, please cite this software (metadata in [CITATION.cff](CITATION.cff)):

> Ren, J. (2026). *cmipget: Agent-ready CMIP7 and CMIP6 climate model data downloader* (Version 0.1.0) [Computer software]. Zenodo. https://doi.org/10.5281/zenodo.24618867

```bibtex
@software{cmipget,
  author    = {Ren, Jie},
  title     = {cmipget: Agent-ready CMIP7 and CMIP6 climate model data downloader},
  version   = {0.1.0},
  year      = {2026},
  publisher = {Zenodo},
  doi       = {10.5281/zenodo.24618867},
  url       = {https://github.com/Radianjayjay/cmipget}
}
```

## Author

Jie Ren, South China Sea Institute of Oceanology, Chinese Academy of Sciences / University of Chinese Academy of Sciences.

- Email: `renjie22@mails.ucas.ac.cn`
- ORCID: [0009-0000-2806-6771](https://orcid.org/0009-0000-2806-6771)
- ResearchGate: [Jie Ren](https://www.researchgate.net/profile/Jie-Ren-126)

## License

MIT. See [LICENSE](LICENSE).
