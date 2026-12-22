<h1 align="center">cmipget</h1>

<p align="center">Find CMIP7 and CMIP6 data, review the transfer size, and verify each NetCDF file.</p>

<p align="center">
<a href="https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml/badge.svg"></a>
<a href="https://pypi.org/project/cmipget/"><img alt="PyPI" src="https://img.shields.io/badge/PyPI-cmipget-blue.svg"></a>
<a href="https://doi.org/10.5281/zenodo.24618867"><img alt="DOI" src="https://zenodo.org/badge/DOI/10.5281/zenodo.24618867.svg"></a>
<a href="https://pypi.org/project/cmipget/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/cmipget.svg"></a>
<a href="LICENSE"><img alt="License: MITNC" src="https://img.shields.io/badge/License-MITNC-blue.svg"></a>
</p>

<p align="center">
<a href="README_zh.md">中文</a> ·
<a href="https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html">Overview & benchmarks</a> ·
<a href="https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=en">Download center demo</a> ·
<a href="docs/guides/user-guide.md">User guide</a> ·
<a href="docs/agents/agent-guide.md">Agent & MCP</a> ·
<a href="docs/agents/prompts.md">Example prompts</a>
</p>

## Quick start

**[Download center demo](https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=en)** · Pause and resume a simulated transfer or inspect individual segments. For your own jobs, open the local link printed by the command below.

**cmipget** · Python 3.10+. Use a virtual environment. The `science` extra enables NetCDF audits.

```bash
# Install the published release
python -m pip install "cmipget[science]"
# To install from source, run the following at the repository root instead
# python -m pip install ".[science]"
cmipget --version
cmipget dashboard ./cmip_data
```

Open the full link printed in the terminal. Keep it private because it grants local control. Choose **New download**, enter your search criteria and review the file list. Approve the plan, then start the download. Open **Active → Details** for progress or **Issues & cancelled** to retry. Under **Completed**, use **Local data** to verify SHA-256 or **Reports** to export HTML.

| Goal | Start here |
|---|---|
| Find models with available data | `cmipget search -p cmip7 -e historical -v tas -f mon --one-member --json` |
| Plan several experiments from a CSV | `cmipget plan create --requirements needs.csv -o ./cmip_data --json` |
| Resume interrupted work | Check `cmipget jobs list --json`, then preview `cmipget repair ./cmip_data --dry-run --json` |
| Delegate to an assistant | [Install the Skill or connect MCP](#ai) |

## Plan a download in the terminal

Find monthly near-surface air temperature for ACCESS-ESM1-6. The year filter selects overlapping files. Each selected file downloads in full.

```bash
cmipget plan create -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon \
  -b tavg-h2m-hxy-u --one-member -yr 2000-2014 -o ./cmip_data --json
```

Review the nested plan’s `coverage`, `bytes_to_download`, `disk_ok`, `warnings`, `notices` and `hints`. Resolve insufficient space and ambiguous members or grids first. Replace `PLAN_ID` with the returned `plan_id`. Add `--yes` to `plan approve` only after explicitly accepting a transfer above the limit (10 GiB by default) or of unknown size.

```bash
cmipget plan inspect PLAN_ID --json
cmipget plan approve PLAN_ID --json
cmipget run PLAN_ID --json
```

Replace `JOB_ID` with `job.job_id` from the CLI response. Wait for the worker to finish before running the last two commands.

```bash
cmipget jobs status JOB_ID --json
cmipget verify ./cmip_data --json
cmipget audit ./cmip_data --scientific --json
```

In a [live ESGF validation run](docs/validation/), all 19 CMIP7 and CMIP6 files passed SHA-256 checks. Resume reused 21,853,360 bytes. A repeat run transferred zero additional file bytes.

<a id="ai"></a>
## Use an AI assistant

> Use cmipget to plan CMIP6 ACCESS-CM2 historical Amon tas with one member per model. Report actual years, file count, size and free disk space. Wait for approval.

Shell agents can install the [bundled Skill](skills/cmipget-agent/SKILL.md). For an MCP client, use the second command to print configuration for this Python environment. Choose either integration.

```bash
cmipget skill install --target agents
cmipget mcp config --command python --json
```

MCP exposes 19 tools and the `download_cmip_data` prompt. Use the same host and job directory for CLI approval and MCP execution.

## Python SDK

```python
from cmipget import CMIPClient, Query

query = Query(
    project="cmip6", source_id=["ACCESS-CM2"], experiment_id=["historical"],
    table_id=["Amon"], variable_id=["tas"], one_member=True,
)
plan = CMIPClient().plan_sync(query, output_dir="./cmip_data", max_total_gb=10)
print(plan.files_to_download, plan.bytes_to_download, plan.disk_ok, plan.exceeds_limit)
print(plan.warnings, plan.notices, plan.hints)
```

## Further reading

- [CMIP7 and CMIP6 identifiers](skills/cmipget-agent/references/cmip7-vs-cmip6.md) covers experiments, tables and branding. CMIP6 queries with a model and variable fall back to Solr when STAC fails or returns no matches.
- The [user guide](docs/guides/user-guide.md) covers resume, mirrors, shared storage, aria2c / IDM exports and Pangeo Zarr. Cloud export requires the `cloud` extra.
- The [agent guide](docs/agents/agent-guide.md) covers job handoff, approval, errors and tool parameters.

## Citation

If you use `cmipget` in research, please cite this software (metadata in [CITATION.cff](CITATION.cff)):

> Ren, J. (2026). *cmipget: Agent-ready CMIP7 and CMIP6 climate model data downloader* [Computer software]. Zenodo. https://doi.org/10.5281/zenodo.24618867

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

## Author

Jie Ren, South China Sea Institute of Oceanology, Chinese Academy of Sciences / University of Chinese Academy of Sciences.

- Email: `renjie22@mails.ucas.ac.cn`
- ORCID: [0009-0000-2806-6771](https://orcid.org/0009-0000-2806-6771)
- ResearchGate: [Jie Ren](https://www.researchgate.net/profile/Jie-Ren-126)

## License

[MIT + NO CLAUDE (MITNC-1.0)](LICENSE). Section 2 excludes Anthropic and related parties and describes the rights of independent users. Downloaded climate data retains its own license.

## Development

See the [architecture map](docs/development/architecture.md), [contribution guide](CONTRIBUTING.md) and [validation records](docs/validation).
