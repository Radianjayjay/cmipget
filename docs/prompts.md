# AI Agent 一键复制提示词手册 / Ready-to-Copy AI Agent Prompts

> **用法说明 / How to Use**
> 1. 点击任意代码块右上角的 **复制（Copy）** 按钮。
> 2. 把提示词中 `[方括号]` 里的变量、年份、情景或保存目录改成你的真实需求。
> 3. 直接粘贴发送给 **Claude Code、Codex、Cursor、Antigravity、Cherry Studio** 或其他支持终端 / MCP 工具的 AI Agent。
>
> 更多背景与配置见：[中文使用手册](user-guide_zh.md) · [English User Guide](user-guide.md) · [中文 Agent/MCP 指南](agent-guide_zh.md) · [English Agent/MCP Guide](agent-guide.md)

## 目录 / Contents

- [中文一键复制提示词（8 类常用科研场景）](#中文一键复制提示词)
  - [1. 万能冷启动（给未配置过 cmipget 的 Agent）](#zh-1)
  - [2. 先查后下：CMIP7 单变量探索与体积确认](#zh-2)
  - [3. 科研成套下载：历史 + 未来情景对齐 + 网格面积（--complete）](#zh-3)
  - [4. CMIP6 大批量高频数据（多段 Range 加速 + 后台任务）](#zh-4)
  - [5. 课题组服务器 / 集群：复用已有本地池或导出 aria2c / wget 清单](#zh-5)
  - [6. Pangeo 云端 Zarr 快速按需切片转存（CMIP6 GCS / AWS）](#zh-6)
  - [7. 本地数据复验 + 投稿前撤回/新版巡检（verify + audit）](#zh-7)
  - [8. 老用户迁移：用中文或 CMIP6 习惯自动查 CMIP7 对应写法](#zh-8)
- [English Ready-to-Copy Prompts (8 Workflows)](#english-ready-to-copy-prompts)
  - [1. Universal Cold-Start (For Any Unconfigured Agent)](#en-1)
  - [2. Inspect First, Download After: Single-Variable CMIP7 Check](#en-2)
  - [3. Research Pair: Historical + Future Alignment + Cell Measures](#en-3)
  - [4. Large CMIP6 High-Frequency Batch (Segmented + Background Job)](#en-4)
  - [5. Lab Server / HPC: Local Pool Reuse & External List Export](#en-5)
  - [6. Pangeo Cloud Zarr Slice-to-NetCDF Export (CMIP6 GCS / AWS)](#en-6)
  - [7. Integrity Check & Pre-Submission Retraction Audit](#en-7)
  - [8. CMIP6-to-CMIP7 Translation Helper](#en-8)

---

## 中文一键复制提示词

> **发送前小贴士**：
> - 如果你本机需要代理才能访问 ESGF，可以在提示词末尾加一句：`如需网络代理，请使用 --proxy http://127.0.0.1:7890。`
> - 如果课题组公共盘已有部分模型数据，加一句：`请通过 --local-root /public/cmip_pool 优先复用已有文件，避免重复下载。`

<a id="zh-1"></a>
### 1. 万能冷启动（给从未安装/配置过 `cmipget` 的 Agent）

适合第一次让 Agent 帮你找并下载 CMIP7 / CMIP6 数据：

```text
请使用开源工具 cmipget（仓库地址 https://github.com/Radianjayjay/cmipget ，PyPI 包名 cmipget）帮我检索并下载气候模式数据。

我的数据需求：
- 代际/项目：[CMIP7（或填 CMIP6）]
- 物理变量：[例如：月平均地表气温 tas / 海表温度 tos / 降水 pr]
- 试验/情景：[例如：historical 和 scen7-m（若不确定请先帮我核对 CMIP7 ID）]
- 时间范围：[例如：1980-2014]
- 成员策略：每个模式只取 1 个成员（优先 r1i1p1f1）
- 保存目录：[./cmip_data]

请严格按以下流程执行：
1. 若未连接 cmipget MCP 工具，直接用 `uvx cmipget ... --json`（或阅读仓库的 skills/cmipget-agent/SKILL.md）调用 CLI。
2. 先运行 `cmipget check` 与 `cmipget search` 核对变量/情景及可用模式列表；不要静默篡改 CMIP6/CMIP7 名称。
3. 运行 `cmipget plan -o [./cmip_data] ... --one-member --json`，向我汇报：可用模式数量、总文件数、总体积（GB）、磁盘剩余空间，以及任何 warnings / notices / hints。
4. 先暂停并等我确认体积与模式清单，再执行 `download`（大文件请开启 `--segmented`）。
5. 下载完成后运行 `cmipget verify [./cmip_data] --json`，输出本地文件路径清单与 SHA-256 校验结果。
```

<a id="zh-2"></a>
### 2. 先查后下：CMIP7 单变量探索与体积确认

适合还不确定 CMIP7 目前有哪些模式已上线时使用：

```text
用 cmipget（优先 MCP 工具；否则用 `uvx cmipget ... --json`）帮我调查 CMIP7 下目前有哪些模式已经发布了 `[historical]` 试验的月平均 `[tas]`（地表气温）：

1. 先调用 `check` / `facets` / `search`（加 `--one-member`），列出所有可用模式、版本、文件数和年份覆盖范围。
2. 再调用 `plan` 评估保存到 `[./data/cmip7_tas]`、截取年份 `[2000-2014]` 时的文件数与总 GB，检查是否有 multi-branding 或 grid 歧义告警。
3. 先把表格汇总发给我，等我挑好模式并确认体积后再下载；如果大文件超过 32 MB，正式下载时请加上 `--segmented`（或 MCP `segmented=true`），结束后跑一次 `verify` 校验 SHA-256。
```

<a id="zh-3"></a>
### 3. 科研成套下载：历史 + 未来情景对齐 + 网格面积（`--complete` + `--with-cell-measures`）

适合做多模式集合平均、全球面积加权平均或趋势对比，只保留同时具备所有实验且附带 `areacello`/`areacella` 的模式：

```text
请用 cmipget 帮我成套下载可用于严格多模式对比的数据，保存到 `[./data/cmip_ensemble]`：

- 项目：`[cmip7（或 cmip6）]`
- 试验：`[historical, scen7-m, scen7-h]`（如用 CMIP6 则填 `historical, ssp245, ssp585`）
- 变量：`[tos, zos]`（频率 `[mon]`，海洋领域 `[ocean]`；如用 CMIP6 请按 table `[Omon]`）
- 年份：`[1985-2100]`

执行要求：
1. 搜索和规划时务必开启 `--complete`（过滤掉缺试验或缺变量的模式）、`--one-member` 和 `--with-cell-measures`（自动附带 `areacello`/`areacella` 或陆海掩膜静态网格）。
2. 先运行 `plan --json`，确认筛选后保留下来的完整模式清单、`notices` 中被剔除的不完整模式、以及总下载体积。
3. 等我确认后，开启 `--segmented` 执行下载（若总大小超过 10 GB，请提示我确认并在确认后传 `--yes` / `confirm_large=true`）。
4. 完成后执行 `verify --json`，汇报所有数据文件与静态网格文件的路径和校验状态。
```

<a id="zh-4"></a>
### 4. CMIP6 大批量高频数据（多段 Range 加速 + 后台任务）

适合日平均（`day`）或 6 小时（`6hr`）数据，避免命令或对话超时：

```text
用 cmipget 从 ESGF-NG 下载 CMIP6 高频数据（预计总体积可能超过 10 GB，请使用后台任务避免超时）：

- 项目：`-p cmip6`
- table / 变量：`[-t Oday -v tos]`（或 `-t day -v pr`）
- 试验：`[historical, ssp585]`
- 模式：`[如留空则先查前 5 个完整模式，或指定 CESM2, CanESM5]`
- 年份：`[2000-2014]`
- 输出目录：`[./data/cmip6_daily]`

请按顺序操作：
1. 先用 `--complete --one-member` 跑 `plan --json`，把完整文件数、总 GB 和磁盘空间发我确认。
2. 我确认体积后，使用后台任务模式（CLI `--background --segmented --yes` 或 MCP `start_download_job(..., segmented=true, confirm_large=true)`）启动下载。
3. 告诉我 `job_id`，每隔约 30 秒查询一次 `jobs status` / `get_download_status` 向我汇报进度，直到完成。
4. 任务结束后对 `[./data/cmip6_daily]` 执行 `verify --json` 与 `audit --json`。
```

<a id="zh-5"></a>
### 5. 课题组服务器 / 集群：复用已有本地池 + 导出外部下载清单

适合服务器公共盘已有历史共享数据，或需要在超算登录节点用 `aria2c` / `wget` / `globus` 批量拉取：

```text
我在课题组服务器工作，请用 cmipget 执行以下准备任务：

- 查询条件：`[-p cmip7 -e historical,scen7-m -v tas -f mon --one-member --complete -yr 1950-2100]`
- 本地输出目录：`[./my_work/tas_data]`
- 公共共享只读数据池：`[/public/data/CMIP_pool]`（请用 `--local-root` 扫描复用已有文件，禁止修改公共盘）
- [可选：校内镜像规则，例如 `--mirror https://esgf-node.example.edu/thredds/fileServer=>http://10.0.0.10/cmip`]

请帮我：
1. 运行 `plan --local-root [/public/data/CMIP_pool] --json`，告诉我哪些文件可以直接复用本地池（`files_reused_local`）、哪些缺失需要补充。
2. 不要直接下载，而是只针对需要补充的数据，用 `cmipget export --format aria2c --out-file [cmip_tas.aria2] ... --local-root [/public/data/CMIP_pool]` 导出下载清单（也请同时给出我可直接运行的 `aria2c -c -x 4 -s 4 -i cmip_tas.aria2` 命令，如有 Globus 链接也一并列出）。
```

<a id="zh-6"></a>
### 6. Pangeo 云端 Zarr 镜像快速按需转存（CMIP6 GCS / AWS）

适合从第三方 Pangeo Google Cloud / AWS 镜像高速拉取切片并导出为本地 NetCDF4（注意：仅限 CMIP6 且会先提示非原始 ESGF 二进制文件）：

```text
请帮我检索第三方 Pangeo 云端 Zarr CMIP6 镜像，并按需导出指定年份的 NetCDF4 文件：

- 变量与 table：`[-v tos -t Omon]`
- 试验：`[historical]`
- 模式：`[CanESM5]`（或先搜全部可用模式列表）
- 年份切片：`[2000-2014]`
- 云源偏好：`[gcs（Google Cloud）或 aws]`
- 输出目录：`[./data/cloud_tos]`

注意：
1. 先执行 `cmipget cloud search`（或 MCP `search_cloud_mirrors`）展示匹配到的 Zarr store 列表与说明（标注无 ESGF SHA-256）。
2. 如需本地转存 NetCDF，需确认当前环境已安装 `cmipget[cloud]`；由于云端导出通过 CLI 执行，请用 `cmipget cloud download -o [./data/cloud_tos] ... -yr [2000-2014] --provider [gcs] --max-stores [2] --json`（如超时/报错缺少依赖请明确告诉我安装命令）。
3. 导出完成后用 `verify` 检查输出目录生成的 `manifest.json` 记录。
```

<a id="zh-7"></a>
### 7. 本地数据完整性复验 + 投稿前撤回/新版巡检

适合投稿前、交接数据时或下载中断恢复后自查已有数据目录：

```text
请使用 cmipget 对我本地的数据目录 `[./cmip_data]` 做完整体检：

1. 运行 `cmipget verify [./cmip_data] --json`（如复用了公共数据池，请附加 `--local-root [/public/data/CMIP_pool]`），检查是否所有文件大小和 SHA-256 都通过，列出任何 `missing`、`size_mismatch`、`checksum_mismatch` 或 `no_checksum` 文件。
2. 运行 `cmipget audit [./cmip_data] --json` 联网对照 ESGF-NG STAC，排查是否有数据集已被 **retracted（撤回）**、有 **superseded（更新版本）**、或属于未入索引/云端镜像来源。
3. 最后整理成一张简洁的体检表给我，并对存在新版或被撤回的模式给出重下命令建议。
```

<a id="zh-8"></a>
### 8. 老用户迁移：用中文/旧 CMIP6 习惯查 CMIP7 对应写法

```text
我以前一直用 acccmip6 / CMIP6，现在想下载 CMIP7 数据但不熟悉新命名。请用 `cmipget check` 帮我翻译并核对下面这些需求在 CMIP7 下的精确检索参数（不要猜，也不要静默替换）：

- 我想要的词条：`["地表气温", "降水", "高排放", "中等排放", "Amon", "ssp245", "ssp585"]`
- 再帮我运行一次 `cmipget facets -p cmip7 -v [tas,pr] --json`，确认目前 ESGF-NG 上实际有哪些 CMIP7 模式和试验可以下载，然后给我列出可直接拷贝运行的 `cmipget search` 与 `cmipget plan` 示例命令。
```

---

## English Ready-to-Copy Prompts

> **Before sending**: Add `--proxy http://127.0.0.1:7890` if your environment requires an HTTP/SOCKS proxy, or `--local-root /shared/cmip_pool` if you already have a read-only shared CMIP archive.

<a id="en-1"></a>
### 1. Universal Cold-Start (For Any Unconfigured Agent)

```text
Please use the open-source tool cmipget (GitHub: https://github.com/Radianjayjay/cmipget , PyPI: cmipget) to search and download climate model data for me.

My data requirements:
- Project: [cmip7 (or cmip6)]
- Variable(s): [e.g., tas, pr, tos]
- Experiment(s): [e.g., historical and scen7-m]
- Years: [e.g., 1980-2014]
- Member policy: one member per model (prefer r1i1p1f1)
- Output directory: [./cmip_data]

Follow this workflow strictly:
1. Prefer cmipget MCP tools if connected; otherwise invoke CLI via `uvx cmipget ... --json` (and read `skills/cmipget-agent/SKILL.md` in the repo if needed).
2. First run `cmipget check` and `cmipget search` to confirm exact CMIP7/CMIP6 IDs and available models without silent guessing.
3. Run `cmipget plan -o [./cmip_data] ... --one-member --json` and show me: matched model count, file count, total GB, free disk space, and all warnings/notices/hints.
4. Wait for my approval of the size and model list before downloading (use `--segmented` for large NetCDF files).
5. Run `cmipget verify [./cmip_data] --json` afterward and report the local file paths and SHA-256 verification summary.
```

<a id="en-2"></a>
### 2. Inspect First, Download After: Single-Variable CMIP7 Check

```text
Use cmipget (MCP tools if available, or `uvx cmipget ... --json`) to inspect what CMIP7 models currently publish monthly `[tas]` for `[historical]`:

1. Run `check` / `facets` / `search` with `--one-member` and list available models, versions, file counts, and year coverage.
2. Run `plan` targeting `[./data/cmip7_tas]` for years `[2000-2014]`, checking file count, total GB, and any branding_suffix or grid ambiguity warnings.
3. Show me the summary table first and wait for my confirmation before downloading. When downloading files >=32 MB, enable `--segmented`, then run `verify` and report the SHA-256 results.
```

<a id="en-3"></a>
### 3. Research Pair: Historical + Future Alignment + Cell Measures (`--complete`)

```text
Use cmipget to download a matched multi-model ensemble set into `[./data/cmip_ensemble]`:

- Project: `[cmip7 (or cmip6)]`
- Experiments: `[historical, scen7-m, scen7-h]` (or `historical, ssp245, ssp585` for CMIP6)
- Variables: `[tos, zos]` (`-f mon -r ocean` for CMIP7, or `-t Omon` for CMIP6)
- Years: `[1985-2100]`

Requirements:
1. Enable `--complete` (drop models missing any experiment/variable pair), `--one-member`, and `--with-cell-measures` (attach `areacello`/`areacella`/`sftof` static grids).
2. Run `plan --json` first and report the surviving models, any dropped incomplete series in `notices`, and total GB.
3. Wait for my confirmation; if total size exceeds 10 GB, ask me explicitly before passing `--yes` / `confirm_large=true`, and use `--segmented`.
4. Finish with `verify --json` and list both data files and cell-measure grid files.
```

<a id="en-4"></a>
### 4. Large CMIP6 High-Frequency Batch (Segmented + Background Job)

```text
Use cmipget to download high-frequency CMIP6 data into `[./data/cmip6_daily]` using a detached background job so nothing times out:

- Flags: `-p cmip6 [-t Oday -v tos] -e [historical,ssp585] -m [CESM2,CanESM5] -yr [2000-2014]`

Workflow:
1. Run `plan` with `--complete --one-member --json` first and show me file count, total GB, and free disk space.
2. After I approve, start a background job (`cmipget download ... --segmented --yes --background --json` or MCP `start_download_job(..., segmented=true, confirm_large=true)`).
3. Return the `job_id` and poll status every ~30s via `jobs status` / `get_download_status` until finished.
4. Run `verify --json` and `audit --json` on `[./data/cmip6_daily]`.
```

<a id="en-5"></a>
### 5. Lab Server / HPC: Local Pool Reuse & External List Export

```text
I am working on a lab cluster. Use cmipget to prepare an ensemble download without touching our shared read-only archive:

- Query: `[-p cmip7 -e historical,scen7-m -v tas -f mon --one-member --complete -yr 1950-2100]`
- Target folder: `[./my_work/tas_data]`
- Shared read-only local pool: `[/public/data/CMIP_pool]` (via `--local-root`)
- [Optional mirror rule: `--mirror https://esgf-node.example.edu/thredds/fileServer=>http://10.0.0.10/cmip`]

Please:
1. Run `plan --local-root [/public/data/CMIP_pool] --json` and tell me how many files can be reused (`files_reused_local`) vs still missing.
2. Do not download via Python; export missing files using `cmipget export --format aria2c --out-file [cmip_tas.aria2] ... --local-root [/public/data/CMIP_pool]` and give me the exact `aria2c` command to run on the transfer node (plus Globus links if available).
```

<a id="en-6"></a>
### 6. Pangeo Cloud Zarr Slice-to-NetCDF Export (CMIP6 GCS / AWS)

```text
Search third-party Pangeo cloud Zarr CMIP6 mirrors and export a specific year slice to NetCDF4:

- Query: `[-v tos -t Omon -e historical -m CanESM5]`
- Years: `[2000-2014]`
- Preferred provider: `[gcs (or aws)]`
- Output directory: `[./data/cloud_tos]`

Instructions:
1. Run `cmipget cloud search` (or MCP `search_cloud_mirrors`) first and show available Zarr stores plus the notice that cloud mirrors have no ESGF SHA-256.
2. Export via CLI (`cmipget cloud download -o [./data/cloud_tos] ... -yr [2000-2014] --provider [gcs] --max-stores [2] --json`), noting `pip install "cmipget[cloud]"` if cloud extras are missing.
3. Run `verify` on `[./data/cloud_tos]` to confirm `manifest.json` recorded the exported files.
```

<a id="en-7"></a>
### 7. Integrity Check & Pre-Submission Retraction Audit

```text
Run a full health check on my existing CMIP directory `[./cmip_data]` using cmipget:

1. Run `cmipget verify [./cmip_data] --json` (add `--local-root [/public/data/CMIP_pool]` if local pool reuse was used) and report any `missing`, `size_mismatch`, `checksum_mismatch`, or `no_checksum` entries.
2. Run `cmipget audit [./cmip_data] --json` against live ESGF-NG STAC to detect any `retracted` or `superseded` datasets, unindexed files, or cloud mirrors.
3. Summarize the results in a table and give exact re-download commands for any retracted or outdated datasets.
```

<a id="en-8"></a>
### 8. CMIP6-to-CMIP7 Translation Helper

```text
I am migrating from acccmip6 / CMIP6 to CMIP7. Use `cmipget check` to translate these terms into exact CMIP7 parameters without silent guessing:

- Terms: `["surface air temperature", "precipitation", "ssp245", "ssp585", "Amon", "Omon"]`
- Also run `cmipget facets -p cmip7 -v [tas,pr,tos] --json` to show which models and experiments are currently live on ESGF-NG, and give me ready-to-run `cmipget search` and `cmipget plan` commands.
```
