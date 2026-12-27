# AI Agent 提示词模板 / AI Agent Prompt Templates

把下面任意一段提示词复制到对话框，把 `[方括号]` 里的变量、年份或路径换成自己的需求，发给 Claude Code、Codex、Cursor、Antigravity 或 Cherry Studio 就能用。

Copy any block below, replace the `[bracketed]` fields, and send it to Claude Code, Codex, Cursor, Antigravity, or Cherry Studio.

相关文档：[中文使用手册](../guides/user-guide_zh.md) · [English User Guide](../guides/user-guide.md) · [中文 Agent/MCP 指南](agent-guide_zh.md) · [English Agent/MCP Guide](agent-guide.md)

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
  - [9. 下载卡顿或报错时的分层节点体检与排查](#zh-9)
  - [10. 追踪 CMIP7 新上线模式（仅提醒不自动下载）与离线查缓存](#zh-10)
  - [11. 生成论文引用与 `cmipget.lock`，或按锁文件复现数据](#zh-11)
- [English prompts](#english-prompts)
  - [1. Cold start for an unconfigured agent](#en-1)
  - [2. Check available models and size before downloading](#en-2)
  - [3. Paired historical and future runs with cell measures](#en-3)
  - [4. Large CMIP6 high-frequency batch in the background](#en-4)
  - [5. Cluster workflow: reuse a shared pool and export aria2c](#en-5)
  - [6. Slice a Pangeo cloud Zarr mirror to NetCDF4](#en-6)
  - [7. Check checksums and audit for retractions](#en-7)
  - [8. Translate CMIP6 or Chinese habits to CMIP7 flags](#en-8)
  - [9. Diagnose stalled transfers and ESGF node health](#en-9)
  - [10. Track new CMIP7 releases (notify-only) and query offline cache](#en-10)
  - [11. Generate paper citations &amp; `cmipget.lock`, or reproduce a lockfile](#en-11)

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
用 cmipget（https://github.com/Radianjayjay/cmipget ，有 MCP 工具就用 MCP，没有就跑 `uvx cmipget ... --json`）帮我看下现在 CMIP7 里 `[historical]` 试验有多少模式发布了月平均 `[tas]`：
1. 跑 `check`、`facets` 和带 `--one-member` 的 `search`，列出模式名、版本、文件数和覆盖年份。
2. 针对 `[2000-2014]` 年、输出到 `[./data/cmip7_tas]` 跑一次 `plan`，算清楚文件数、总 GB，看有没有 branding_suffix 或 grid 重名告警。
3. 把清单和体积发我挑模式，先别下；等我回话再开始下载，超过 32 MB 的文件加上 `--segmented`，下完用 `verify` 查一遍 SHA-256。
```

<a id="zh-3"></a>
### 3. 历史 + 未来情景成套下载（带网格面积）

```text
用 cmipget（https://github.com/Radianjayjay/cmipget）帮我下载一套试验和变量都对齐的多模式数据，放到 `[./data/cmip_ensemble]`：
- 项目：`[cmip7 或 cmip6]`
- 试验：`[historical, scen7-m, scen7-h]`（CMIP6 用 `historical, ssp245, ssp585`）
- 变量：`[tos, zos]`（CMIP7 配 `-f mon -r ocean`，CMIP6 配 `-t Omon`）
- 年份：`[1985-2100]`

查询和规划时打开 `--complete`（缺任一试验或变量的模式直接过滤掉）、`--one-member` 和 `--with-cell-measures`（顺便带上 `areacello`/`areacella`/`sftof` 静态网格）。先跑 `plan --json`，告诉我留下来哪些完整模式、`notices` 里踢掉了哪些、总共多少 GB。等我确认再开始下载；如果超过 10 GB，先问我确认后再传 `--yes` / `confirm_large=true`，下载时打开 `--segmented`，结束后跑 `verify --json`。
```

<a id="zh-4"></a>
### 4. CMIP6 高频大批量后台下载

```text
用 cmipget（https://github.com/Radianjayjay/cmipget）下载 CMIP6 日平均数据到 `[./data/cmip6_daily]`（`-p cmip6 [-t Oday -v tos] -e [historical,ssp585] -m [CESM2,CanESM5] -yr [2000-2030]`）。

请用 `plan create --complete --one-member --json` 冻结计划，告诉我每个试验的覆盖年份、文件数、总字节、磁盘空间和计划 ID。先停在审批前。我同意后，用同一计划 ID 审批并启动后台任务，给我任务 ID。跟踪至结束，再做 SHA-256 校验与在线版本审计。
```

<a id="zh-5"></a>
### 5. 实验室服务器：先读公共盘，剩下的导出给 aria2c

```text
我在服务器算节点用 cmipget（https://github.com/Radianjayjay/cmipget）干活，不想重复下载公共盘里已经有的 CMIP 文件，也不直接用 Python 拉大文件：
- 查询：`[-p cmip7 -e historical,scen7-m -v tas -f mon --one-member --complete -yr 1950-2100]`
- 我的工作目录：`[./my_work/tas_data]`
- 公共只读数据池：`[/public/data/CMIP_pool]`
- [可选镜像：`--mirror https://esgf-node.example.edu/thredds/fileServer=>http://10.0.0.10/cmip`]

帮我跑 `plan --local-root [/public/data/CMIP_pool] --json`，看哪些文件能直接复用本地池（`files_reused_local`），哪些需要现下。剩下的文件不要直接下载，用 `cmipget export --format aria2c --out-file [cmip_tas.aria2] ... --local-root [/public/data/CMIP_pool]` 导出列表，再给我一句能直接运行的 `aria2c` 命令（如果返回了 Globus 链接也一并发我）。
```

<a id="zh-6"></a>
### 6. 从 Pangeo 云端 Zarr 按年份切 NetCDF

```text
用 cmipget（https://github.com/Radianjayjay/cmipget）帮我在第三方 Pangeo GCS/AWS 云端 Zarr 镜像里找 CMIP6 数据并切一段年份转成 NetCDF4：
- 条件：`[-v tos -t Omon -e historical -m CanESM5]`
- 年份：`[2000-2014]`
- 云端源：`[gcs 或 aws]`
- 输出目录：`[./data/cloud_tos]`

先跑 `cmipget cloud search`（或 MCP `search_cloud_mirrors`）给我看有哪些 Zarr store，然后用 `cmipget cloud download -o [./data/cloud_tos] ... -yr [2000-2014] --provider [gcs] --max-stores [2] --json` 导出（如果提示缺 `cmipget[cloud]` 依赖直接告诉我怎么装）。完事后跑一遍 `verify` 看看 `manifest.json` 记录正常没有。注意云端 Zarr 导出文件没有 ESGF 原生 SHA-256。
```

<a id="zh-7"></a>
### 7. 本地数据复验和撤回检查

```text
用 cmipget（https://github.com/Radianjayjay/cmipget）帮我检查一下本地目录 `[./cmip_data]` 里的数据靠不靠谱：
1. 跑 `cmipget verify [./cmip_data] --json`（如果用过公共盘复用，加上 `--local-root [/public/data/CMIP_pool]`），看看文件大小和 SHA-256 有没有 `missing`、`size_mismatch`、`checksum_mismatch` 或 `no_checksum`。
2. 跑 `cmipget audit [./cmip_data] --json` 对照 ESGF-NG 线上记录，看有没有数据被撤回（`retracted`）或者出了新版本（`superseded`）。
3. 给我列个结果清单，如果有撤回或旧版，顺便写出重新下载的命令。
```

<a id="zh-8"></a>
### 8. 把旧的 CMIP6/中文习惯转成 CMIP7 参数

```text
我以前一直用 acccmip6 下 CMIP6，不太清楚 CMIP7 新字段怎么写。用 cmipget（https://github.com/Radianjayjay/cmipget）跑 `cmipget check` 帮我对照下面这几个词在 CMIP7 下该填什么参数（不要猜着改，把匹配结果列出来就行）：

`["地表气温", "降水", "高排放", "中等排放", "Amon", "ssp245", "ssp585"]`

顺便跑一次 `cmipget facets -p cmip7 -v [tas,pr] --json`，看现在 ESGF-NG 上哪些 CMIP7 模式和试验已经有数据，最后给我几条可以直接粘贴运行的 `cmipget search` 和 `cmipget plan create` 命令。
```

<a id="zh-9"></a>
### 9. 下载卡顿或报错时的分层节点体检与排查

```text
我用 cmipget（https://github.com/Radianjayjay/cmipget）下载的目录 `[./cmip_data]` 好像卡住了或一直在重试，先不要强杀进程，也不要删 `.part` 文件：
1. 跑 `check_environment`（或 `cmipget doctor --json`）分层检查检索、目录与文件 Range 节点连通性。
2. 跑 `get_download_status` 和 `diagnose_download`（或 `cmipget repair [./cmip_data] --dry-run --json`），告诉我有没有活跃 writer、哪些文件处于 HTTP 429 冷却（`retry_at`）、哪些失败了。
3. 汇总原因并给我下一步建议，等我确认再执行修复或清理历史任务（`prune_jobs`）。
```

<a id="zh-10"></a>
### 10. 追踪 CMIP7 新上线模式（仅提醒不自动下载）与离线查缓存

```text
我想用 cmipget（https://github.com/Radianjayjay/cmipget）持续关注 CMIP7 `[historical]` 试验月均 `[tas]` 有没有新模式发布，但不要自动下载：
1. 用 `manage_catalog(action="sync_cv", project="cmip7")`（或 `cmipget catalog sync-cv -p cmip7 --json`）同步最新 WCRP 词表。
2. 注册一个仅通知订阅 `name="[cmip7-hist-tas]"`（`manage_catalog(action="subscribe", ...)` 或 `cmipget catalog subscribe`），并立刻执行一次 `check_subscriptions` 汇报当前基线。
3. 如果当前网络访问 ESGF 超时，就改用 `manage_catalog(action="offline", ...)`（`cmipget catalog offline`）直接查本地缓存快照并标注“未联机核验”。
```

<a id="zh-11"></a>
### 11. 生成论文引用与 `cmipget.lock`，或按锁文件复现数据

```text
我准备投稿，需要用 cmipget（https://github.com/Radianjayjay/cmipget）把本地目录 `[./cmip_data]` 用到的全部 CMIP 模式整理成论文引用和可复现锁文件：
1. 调用 `generate_citations(path="[./cmip_data]", fmt="bibtex", lock_output="[./cmipget.lock]")`（或跑 `cmipget cite [./cmip_data] --format bibtex --lock [./cmipget.lock] --json`），给我 BibTeX 条目、Markdown 数据表，以及随附 GitHub/Zenodo 仓库提交的 `cmipget.lock` 路径。
2. 如果我反过来提供了一份别人的 `[./cmipget.lock]`，请调用 `reproduce_lockfile(lockfile="[./cmipget.lock]", output_dir="[./repro_data]", freeze_plan=True)`（或 `cmipget reproduce [./cmipget.lock] -o [./repro_data] --freeze --json`），把匹配到的文件数、总 GB、是否有 `retracted` / `superseded` 告警和 `plan_id` 发我确认，等我批准后再下载。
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
Use cmipget (https://github.com/Radianjayjay/cmipget ; MCP tools if connected, or `uvx cmipget ... --json`) to check which CMIP7 models currently publish monthly `[tas]` for `[historical]`:
1. Run `check`, `facets`, and `search --one-member`, and list the models, versions, file counts, and year coverage.
2. Run `plan` for `[2000-2014]` targeting `[./data/cmip7_tas]`, checking file count, total GB, and any `branding_suffix` or `grid_label` warnings.
3. Show me the summary table first and hold off downloading until I confirm. Use `--segmented` for files >= 32 MB and run `verify` when finished.
```

<a id="en-3"></a>
### 3. Paired historical and future runs with cell measures

```text
Use cmipget (https://github.com/Radianjayjay/cmipget) to fetch an aligned multi-model set into `[./data/cmip_ensemble]`:
- Project: `[cmip7 or cmip6]`
- Experiments: `[historical, scen7-m, scen7-h]` (`historical, ssp245, ssp585` for CMIP6)
- Variables: `[tos, zos]` (`-f mon -r ocean` for CMIP7, `-t Omon` for CMIP6)
- Years: `[1985-2100]`

Turn on `--complete` (drop models missing any experiment or variable), `--one-member`, and `--with-cell-measures` (`areacello`/`areacella`/`sftof`). Run `plan --json` first so I can see the surviving models, dropped series in `notices`, and total GB. Ask before passing `--yes` / `confirm_large=true` if total size is over 10 GB, download with `--segmented`, and finish with `verify --json`.
```

<a id="en-4"></a>
### 4. Large CMIP6 high-frequency batch in the background

```text
Use cmipget (https://github.com/Radianjayjay/cmipget) to download CMIP6 high-frequency files into `[./data/cmip6_daily]` using `-p cmip6 [-t Oday -v tos] -e [historical,ssp585] -m [CESM2,CanESM5] -yr [2000-2030]`.

Use `plan create --complete --one-member --json`. Report years per experiment, file count, bytes, free space and the plan ID. Stop before approval. Once I agree, approve and run the same ID in the background, return the job ID and monitor to completion. Verify SHA-256 and audit online versions.
```

<a id="en-5"></a>
### 5. Cluster workflow: reuse a shared pool and export aria2c

```text
I am on a cluster using cmipget (https://github.com/Radianjayjay/cmipget) and want to reuse an existing shared archive before exporting remaining downloads to aria2c:
- Query: `[-p cmip7 -e historical,scen7-m -v tas -f mon --one-member --complete -yr 1950-2100]`
- My folder: `[./my_work/tas_data]`
- Shared read-only pool: `[/public/data/CMIP_pool]` (`--local-root`)
- [Optional mirror rule: `--mirror https://esgf-node.example.edu/thredds/fileServer=>http://10.0.0.10/cmip`]

Run `plan --local-root [/public/data/CMIP_pool] --json` to show what can be reused (`files_reused_local`) vs downloaded. Instead of downloading with Python, export the missing URLs via `cmipget export --format aria2c --out-file [cmip_tas.aria2] ... --local-root [/public/data/CMIP_pool]` and give me the `aria2c` command to run (plus any Globus URLs returned).
```

<a id="en-6"></a>
### 6. Slice a Pangeo cloud Zarr mirror to NetCDF4

```text
Use cmipget (https://github.com/Radianjayjay/cmipget) to search third-party Pangeo cloud Zarr CMIP6 stores and export a year slice to local NetCDF4:
- Query: `[-v tos -t Omon -e historical -m CanESM5]`
- Years: `[2000-2014]`
- Provider: `[gcs or aws]`
- Output directory: `[./data/cloud_tos]`

Run `cmipget cloud search` (or MCP `search_cloud_mirrors`) first to list matching stores and note that cloud mirrors have no ESGF SHA-256. Then export via `cmipget cloud download -o [./data/cloud_tos] ... -yr [2000-2014] --provider [gcs] --max-stores [2] --json` (tell me if `cmipget[cloud]` needs to be installed), and check `manifest.json` with `verify`.
```

<a id="en-7"></a>
### 7. Check checksums and audit for retractions

```text
Check my local folder `[./cmip_data]` with cmipget (https://github.com/Radianjayjay/cmipget):
1. Run `cmipget verify [./cmip_data] --json` (add `--local-root [/public/data/CMIP_pool]` if local pool reuse was used) and list any `missing`, `size_mismatch`, `checksum_mismatch`, or `no_checksum` files.
2. Run `cmipget audit [./cmip_data] --json` against live ESGF-NG STAC to catch any `retracted` or `superseded` datasets.
3. Give me a short table of the results and exact re-download commands for any retracted or outdated datasets.
```

<a id="en-8"></a>
### 8. Translate CMIP6 or Chinese habits to CMIP7 flags

```text
I am used to acccmip6 and CMIP6 and need the matching CMIP7 parameters. Use cmipget (https://github.com/Radianjayjay/cmipget) to run `cmipget check` on these terms without modifying anything silently:
`["surface air temperature", "precipitation", "ssp245", "ssp585", "Amon", "Omon"]`

Also run `cmipget facets -p cmip7 -v [tas,pr,tos] --json` to show what CMIP7 models and experiments are currently live on ESGF-NG, and print copy-paste `cmipget search` and `cmipget plan create` commands.
```

<a id="en-9"></a>
### 9. Diagnose stalled transfers and ESGF node health

```text
My cmipget (https://github.com/Radianjayjay/cmipget) download in `[./cmip_data]` looks stalled or retrying. Do NOT kill running jobs or delete `.part` files yet:
1. Run `check_environment` (or `cmipget doctor --json`) to test ESGF search, THREDDS catalog, and file Range layers separately.
2. Run `get_download_status` and `diagnose_download` (plus `repair_download(path="[./cmip_data]", dry_run=True)`), and tell me if an active writer holds the lock, which hosts are in HTTP 429 cooldown (`retry_at`), and which files failed.
3. Summarize the root cause and wait for my approval before repairing or pruning old finished jobs (`prune_jobs`).
```

<a id="en-10"></a>
### 10. Track new CMIP7 releases (notify-only) and query offline cache

```text
I want to use cmipget (https://github.com/Radianjayjay/cmipget) to track newly published CMIP7 `[historical]` monthly `[tas]` models without auto-downloading anything:
1. Sync the latest WCRP Controlled Vocabulary via `manage_catalog(action="sync_cv", project="cmip7")` (or `cmipget catalog sync-cv -p cmip7 --json`).
2. Register a notify-only subscription named `"[cmip7-hist-tas]"` (`manage_catalog(action="subscribe", ...)` or `cmipget catalog subscribe`) and run `check_subscriptions` to establish the baseline.
3. If ESGF is temporarily unreachable, fall back to `manage_catalog(action="offline", ...)` (`cmipget catalog offline`) and clearly note that results are from local cached snapshots.
```

<a id="en-11"></a>
### 11. Generate paper citations &amp; `cmipget.lock`, or reproduce a lockfile

```text
I am preparing a manuscript and want to use cmipget (https://github.com/Radianjayjay/cmipget) for paper-ready citations plus a deterministic lockfile for `[./cmip_data]`:
1. Run `generate_citations(path="[./cmip_data]", fmt="bibtex", lock_output="[./cmipget.lock]")` (or `cmipget cite [./cmip_data] --format bibtex --lock [./cmipget.lock] --json`) and return the BibTeX entries, Markdown dataset table, and the saved `cmipget.lock` path.
2. When I give you an existing `[./cmipget.lock]` to reproduce, run `reproduce_lockfile(lockfile="[./cmipget.lock]", output_dir="[./repro_data]", freeze_plan=True)` (or `cmipget reproduce [./cmipget.lock] -o [./repro_data] --freeze --json`), report matched files, total GB, any `retracted` / `superseded` warnings, and the `plan_id`, and wait for my approval before downloading.
```
