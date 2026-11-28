# AI Agent 提示词模板 / AI Agent Prompt Templates

把下面任意一段提示词复制到对话框，把 `[方括号]` 里的变量、年份或路径换成自己的需求，发给 Claude Code、Codex、Cursor、Antigravity 或 Cherry Studio 就能用。

Copy any block below, replace the `[bracketed]` fields, and send it to Claude Code, Codex, Cursor, Antigravity, or Cherry Studio.

相关文档：[中文使用手册](user-guide_zh.md) · [English User Guide](user-guide.md) · [中文 Agent/MCP 指南](agent-guide_zh.md) · [English Agent/MCP Guide](agent-guide.md)

## 目录 / Contents

- [中文提示词](#中文提示词)
  - [1. 第一次用（没配过环境）](#zh-1)
  - [2. 先看有哪些模式、算好体积再下](#zh-2)
  - [3. 历史 + 未来情景成套下载（带网格面积）](#zh-3)
  - [4. CMIP6 高频大批量后台下载](#zh-4)
  - [5. 实验室服务器：先读公共盘，剩下的导出给 aria2c](#zh-5)
  - [6. 从 Pangeo 云端 Zarr 按年份切 NetCDF](#zh-6)
  - [7. 本地数据复验和撤回检查](#zh-7)
  - [8. 把旧的 CMIP6/中文习惯转成 CMIP7 参数](#zh-8)
- [English prompts](#english-prompts)
  - [1. Cold start for an unconfigured agent](#en-1)
  - [2. Check available models and size before downloading](#en-2)
  - [3. Paired historical and future runs with cell measures](#en-3)
  - [4. Large CMIP6 high-frequency batch in the background](#en-4)
  - [5. Cluster workflow: reuse a shared pool and export aria2c](#en-5)
  - [6. Slice a Pangeo cloud Zarr mirror to NetCDF4](#en-6)
  - [7. Check checksums and audit for retractions](#en-7)
  - [8. Translate CMIP6 or Chinese habits to CMIP7 flags](#en-8)

## 中文提示词

如果你的网络环境需要走代理，可在提示词末尾补一句：`走代理 http://127.0.0.1:7890。` 公共存储盘里已经放了一批 CMIP 数据的话，补一句：`先用 --local-root /public/cmip_pool 检查本地已有文件。`

<a id="zh-1"></a>
### 1. 第一次用（没配过环境）

```text
帮我用 cmipget（GitHub: https://github.com/Radianjayjay/cmipget ，PyPI: cmipget）找并下载气候模式数据。如果当前环境没有接 cmipget 的 MCP 工具，就用 `uvx cmipget ... --json` 跑命令，用法可看仓库里的 skills/cmipget-agent/SKILL.md。

我想找的数据：
- 项目：[cmip7 或 cmip6]
- 变量：[例如 tas / tos / pr]
- 试验：[例如 historical 和 scen7-m]
- 年份：[例如 1980-2014]
- 成员：每个模式只下 1 个成员（有 r1i1p1f1 优先用它）
- 下载到：[./cmip_data]

先跑 `cmipget check` 和 `cmipget search` 查有哪些模式（别自动替我改 CMIP6/CMIP7 试验名，提示出来就行），再跑 `cmipget plan -o [./cmip_data] ... --one-member --json`，把可用模式数、文件数、总体积、剩余磁盘空间和 warnings/hints 发给我看。等我确认后再下载（文件大就加上 `--segmented`），下完跑一遍 `cmipget verify [./cmip_data] --json` 汇报文件列表和 SHA-256 结果。
```

<a id="zh-2"></a>
### 2. 先看有哪些模式、算好体积再下

```text
用 cmipget（有 MCP 工具就用 MCP，没有就跑 `uvx cmipget ... --json`）帮我看下现在 CMIP7 里 `[historical]` 试验有多少模式发布了月平均 `[tas]`：
1. 跑 `check`、`facets` 和带 `--one-member` 的 `search`，列出模式名、版本、文件数和覆盖年份。
2. 针对 `[2000-2014]` 年、输出到 `[./data/cmip7_tas]` 跑一次 `plan`，算清楚文件数、总 GB，看有没有 branding_suffix 或 grid 重名告警。
3. 把清单和体积发我挑模式，先别下；等我回话再开始下载，超过 32 MB 的文件加上 `--segmented`，下完用 `verify` 查一遍 SHA-256。
```

<a id="zh-3"></a>
### 3. 历史 + 未来情景成套下载（带网格面积）

```text
用 cmipget 帮我下载一套试验和变量都对齐的多模式数据，放到 `[./data/cmip_ensemble]`：
- 项目：`[cmip7 或 cmip6]`
- 试验：`[historical, scen7-m, scen7-h]`（CMIP6 用 `historical, ssp245, ssp585`）
- 变量：`[tos, zos]`（CMIP7 配 `-f mon -r ocean`，CMIP6 配 `-t Omon`）
- 年份：`[1985-2100]`

查询和规划时打开 `--complete`（缺任一试验或变量的模式直接过滤掉）、`--one-member` 和 `--with-cell-measures`（顺便带上 `areacello`/`areacella`/`sftof` 静态网格）。先跑 `plan --json`，告诉我留下来哪些完整模式、`notices` 里踢掉了哪些、总共多少 GB。等我确认再开始下载；如果超过 10 GB，先问我确认后再传 `--yes` / `confirm_large=true`，下载时打开 `--segmented`，结束后跑 `verify --json`。
```

<a id="zh-4"></a>
### 4. CMIP6 高频大批量后台下载

```text
用 cmipget 下载 CMIP6 日平均数据到 `[./data/cmip6_daily]`（`-p cmip6 [-t Oday -v tos] -e [historical,ssp585] -m [CESM2,CanESM5] -yr [2000-2014]`）。

先带上 `--complete --one-member` 跑一次 `plan --json` 告诉我文件数、总体积和剩余空间。我确认后，改用后台模式启动（CLI 加 `--background --segmented --yes`，或 MCP 调 `start_download_job(..., segmented=true, confirm_large=true)`），把 `job_id` 发我。然后隔 30 秒左右帮我查一次 `jobs status` / `get_download_status`，下完后跑 `verify --json` 和 `audit --json`。
```

<a id="zh-5"></a>
### 5. 实验室服务器：先读公共盘，剩下的导出给 aria2c

```text
我在服务器算节点干活，不想重复下载公共盘里已经有的 CMIP 文件，也不直接用 Python 拉大文件：
- 查询：`[-p cmip7 -e historical,scen7-m -v tas -f mon --one-member --complete -yr 1950-2100]`
- 我的工作目录：`[./my_work/tas_data]`
- 公共只读数据池：`[/public/data/CMIP_pool]`
- [可选镜像：`--mirror https://esgf-node.example.edu/thredds/fileServer=>http://10.0.0.10/cmip`]

帮我跑 `plan --local-root [/public/data/CMIP_pool] --json`，看哪些文件能直接复用本地池（`files_reused_local`），哪些需要现下。剩下的文件不要直接下载，用 `cmipget export --format aria2c --out-file [cmip_tas.aria2] ... --local-root [/public/data/CMIP_pool]` 导出列表，再给我一句能直接运行的 `aria2c` 命令（如果返回了 Globus 链接也一并发我）。
```

<a id="zh-6"></a>
### 6. 从 Pangeo 云端 Zarr 按年份切 NetCDF

```text
帮我在第三方 Pangeo GCS/AWS 云端 Zarr 镜像里找 CMIP6 数据并切一段年份转成 NetCDF4：
- 条件：`[-v tos -t Omon -e historical -m CanESM5]`
- 年份：`[2000-2014]`
- 云端源：`[gcs 或 aws]`
- 输出目录：`[./data/cloud_tos]`

先跑 `cmipget cloud search`（或 MCP `search_cloud_mirrors`）给我看有哪些 Zarr store，然后用 `cmipget cloud download -o [./data/cloud_tos] ... -yr [2000-2014] --provider [gcs] --max-stores [2] --json` 导出（如果提示缺 `cmipget[cloud]` 依赖直接告诉我怎么装）。完事后跑一遍 `verify` 看看 `manifest.json` 记录正常没有。注意云端 Zarr 导出文件没有 ESGF 原生 SHA-256。
```

<a id="zh-7"></a>
### 7. 本地数据复验和撤回检查

```text
帮我检查一下本地目录 `[./cmip_data]` 里的数据靠不靠谱：
1. 跑 `cmipget verify [./cmip_data] --json`（如果用过公共盘复用，加上 `--local-root [/public/data/CMIP_pool]`），看看文件大小和 SHA-256 有没有 `missing`、`size_mismatch`、`checksum_mismatch` 或 `no_checksum`。
2. 跑 `cmipget audit [./cmip_data] --json` 对照 ESGF-NG 线上记录，看有没有数据被撤回（`retracted`）或者出了新版本（`superseded`）。
3. 给我列个结果清单，如果有撤回或旧版，顺便写出重新下载的命令。
```

<a id="zh-8"></a>
### 8. 把旧的 CMIP6/中文习惯转成 CMIP7 参数

```text
我以前一直用 acccmip6 下 CMIP6，不太清楚 CMIP7 新字段怎么写。用 `cmipget check` 帮我对照下面这几个词在 CMIP7 下该填什么参数（不要猜着改，把匹配结果列出来就行）：

`["地表气温", "降水", "高排放", "中等排放", "Amon", "ssp245", "ssp585"]`

顺便跑一次 `cmipget facets -p cmip7 -v [tas,pr] --json`，看现在 ESGF-NG 上哪些 CMIP7 模式和试验已经有数据，最后给我几条可以直接粘贴运行的 `cmipget search` 和 `cmipget plan` 命令。
```

---

## English prompts

If you are behind a proxy, add `--proxy http://127.0.0.1:7890` to your request. If your cluster has a shared CMIP directory, add `Check --local-root /shared/cmip_pool first so existing files are reused.`

<a id="en-1"></a>
### 1. Cold start for an unconfigured agent

```text
Use cmipget (GitHub: https://github.com/Radianjayjay/cmipget , PyPI: cmipget) to find and download climate model data. If cmipget MCP tools are not connected, run `uvx cmipget ... --json` in the shell (see `skills/cmipget-agent/SKILL.md` in the repo).

What I want:
- Project: [cmip7 or cmip6]
- Variable(s): [e.g. tas, pr, tos]
- Experiment(s): [e.g. historical and scen7-m]
- Years: [e.g. 1980-2014]
- Member: one member per model (prefer r1i1p1f1)
- Output folder: [./cmip_data]

First run `cmipget check` and `cmipget search` to see what models are available (do not silently rewrite CMIP6/CMIP7 experiment IDs, just show any hints). Then run `cmipget plan -o [./cmip_data] ... --one-member --json` and show me the model count, file count, total GB, free disk space, and warnings/hints. Wait for my OK before downloading (enable `--segmented` for large NetCDF files), and finish with `cmipget verify [./cmip_data] --json`.
```

<a id="en-2"></a>
### 2. Check available models and size before downloading

```text
Use cmipget (MCP tools if connected, or `uvx cmipget ... --json`) to check which CMIP7 models currently publish monthly `[tas]` for `[historical]`:
1. Run `check`, `facets`, and `search --one-member`, and list the models, versions, file counts, and year coverage.
2. Run `plan` for `[2000-2014]` targeting `[./data/cmip7_tas]`, checking file count, total GB, and any `branding_suffix` or `grid_label` warnings.
3. Show me the summary table first and hold off downloading until I confirm. Use `--segmented` for files >= 32 MB and run `verify` when finished.
```

<a id="en-3"></a>
### 3. Paired historical and future runs with cell measures

```text
Use cmipget to fetch an aligned multi-model set into `[./data/cmip_ensemble]`:
- Project: `[cmip7 or cmip6]`
- Experiments: `[historical, scen7-m, scen7-h]` (`historical, ssp245, ssp585` for CMIP6)
- Variables: `[tos, zos]` (`-f mon -r ocean` for CMIP7, `-t Omon` for CMIP6)
- Years: `[1985-2100]`

Turn on `--complete` (drop models missing any experiment or variable), `--one-member`, and `--with-cell-measures` (`areacello`/`areacella`/`sftof`). Run `plan --json` first so I can see the surviving models, dropped series in `notices`, and total GB. Ask before passing `--yes` / `confirm_large=true` if total size is over 10 GB, download with `--segmented`, and finish with `verify --json`.
```

<a id="en-4"></a>
### 4. Large CMIP6 high-frequency batch in the background

```text
Download CMIP6 high-frequency files into `[./data/cmip6_daily]` using `-p cmip6 [-t Oday -v tos] -e [historical,ssp585] -m [CESM2,CanESM5] -yr [2000-2014]`.

Run `plan --complete --one-member --json` first and show me the file count, total GB, and free space. Once I confirm, start a background job (`cmipget download ... --segmented --yes --background --json` or MCP `start_download_job(..., segmented=true, confirm_large=true)`), give me the `job_id`, check `jobs status` / `get_download_status` roughly every 30s until done, then run `verify --json` and `audit --json`.
```

<a id="en-5"></a>
### 5. Cluster workflow: reuse a shared pool and export aria2c

```text
I am on a cluster and want to reuse an existing shared archive before exporting remaining downloads to aria2c:
- Query: `[-p cmip7 -e historical,scen7-m -v tas -f mon --one-member --complete -yr 1950-2100]`
- My folder: `[./my_work/tas_data]`
- Shared read-only pool: `[/public/data/CMIP_pool]` (`--local-root`)
- [Optional mirror rule: `--mirror https://esgf-node.example.edu/thredds/fileServer=>http://10.0.0.10/cmip`]

Run `plan --local-root [/public/data/CMIP_pool] --json` to show what can be reused (`files_reused_local`) vs downloaded. Instead of downloading with Python, export the missing URLs via `cmipget export --format aria2c --out-file [cmip_tas.aria2] ... --local-root [/public/data/CMIP_pool]` and give me the `aria2c` command to run (plus any Globus URLs returned).
```

<a id="en-6"></a>
### 6. Slice a Pangeo cloud Zarr mirror to NetCDF4

```text
Search third-party Pangeo cloud Zarr CMIP6 stores and export a year slice to local NetCDF4:
- Query: `[-v tos -t Omon -e historical -m CanESM5]`
- Years: `[2000-2014]`
- Provider: `[gcs or aws]`
- Output directory: `[./data/cloud_tos]`

Run `cmipget cloud search` (or MCP `search_cloud_mirrors`) first to list matching stores and note that cloud mirrors have no ESGF SHA-256. Then export via `cmipget cloud download -o [./data/cloud_tos] ... -yr [2000-2014] --provider [gcs] --max-stores [2] --json` (tell me if `cmipget[cloud]` needs to be installed), and check `manifest.json` with `verify`.
```

<a id="en-7"></a>
### 7. Check checksums and audit for retractions

```text
Check my local folder `[./cmip_data]` with cmipget:
1. Run `cmipget verify [./cmip_data] --json` (add `--local-root [/public/data/CMIP_pool]` if local pool reuse was used) and list any `missing`, `size_mismatch`, `checksum_mismatch`, or `no_checksum` files.
2. Run `cmipget audit [./cmip_data] --json` against live ESGF-NG STAC to catch any `retracted` or `superseded` datasets.
3. Give me a short table of the results and exact re-download commands for any retracted or outdated datasets.
```

<a id="en-8"></a>
### 8. Translate CMIP6 or Chinese habits to CMIP7 flags

```text
I am used to acccmip6 and CMIP6 and need the matching CMIP7 parameters. Run `cmipget check` on these terms without modifying anything silently:
`["surface air temperature", "precipitation", "ssp245", "ssp585", "Amon", "Omon"]`

Also run `cmipget facets -p cmip7 -v [tas,pr,tos] --json` to show what CMIP7 models and experiments are currently live on ESGF-NG, and print copy-paste `cmipget search` and `cmipget plan` commands.
```
