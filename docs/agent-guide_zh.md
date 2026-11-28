# cmipget AI Agent 与 MCP 接入指南

> **快速导航**：[项目首页](../README_zh.md) · [一键复制 AI 提示词](prompts.md) · [中文使用手册](user-guide_zh.md) · [English Agent/MCP Guide](agent-guide.md)

## 目录

- [1. 三种 Agent 接入模式对比](#1-三种-agent-接入模式对比)
- [2. 客户端一键安装与配置（Skill / MCP）](#2-客户端一键安装与配置skill--mcp)
- [3. Agent 强制 5 步安全工作流](#3-agent-强制-5-步安全工作流)
- [4. MCP 工具全览（12 个工具精确签名与说明）](#4-mcp-工具全览12-个工具精确签名与说明)
- [5. CLI `--json` 协议与确定性状态码处理](#5-cli---json-协议与确定性状态码处理)
- [6. 大批量防超时与科研最佳实践](#6-大批量防超时与科研最佳实践)
- [7. 安全边界与信任模型](#7-安全边界与信任模型)

---

## 1. 三种 Agent 接入模式对比

| 接入方式 | 适合客户端 | 核心优势 | 前置条件 |
|---|---|---|---|
| **MCP Server (`cmipget mcp`)** | Claude Desktop、Claude Code、Cursor、Cherry Studio、Antigravity 等 | 原生工具 Schema、无需拼长 CLI 命令、支持大批量非阻塞 `start_download_job` | 客户端配置 JSON（支持 `uvx` 免装） |
| **Agent Skill + CLI `--json`** | Claude Code、Codex、Cursor、Antigravity 等具备终端能力的 Agent | 覆盖全部能力（含 `cmipget cloud download` 云转存），`--json` 结构稳定 | `uvx cmipget` 或 `pip install cmipget` |
| **零配置纯提示词引导** | 任意具备终端或网页抓取能力的通用 Agent | 对用户零门槛，直接粘贴 [一键复制提示词](prompts.md) + 仓库 URL 即可运行 | 本机有 `uv` / Python 环境 |

---

## 2. 客户端一键安装与配置（Skill / MCP）

### 2.1 一键安装内置 Agent Skill（`cmipget-agent`）

`cmipget` 软件包与仓库 [skills/cmipget-agent/SKILL.md](../skills/cmipget-agent/SKILL.md) 完全同步，可通过一条命令安装到对应客户端技能目录：

```bash
cmipget skill install --target agents       # ~/.agents/skills/cmipget-agent（默认）
cmipget skill install --target claude       # ~/.claude/skills/cmipget-agent
cmipget skill install --target codex        # ~/.codex/skills/cmipget-agent
cmipget skill install --target cursor       # ~/.cursor/skills/cmipget-agent
cmipget skill install --target antigravity  # ~/.gemini/antigravity/skills/cmipget-agent
cmipget skill install --target custom --dir /path/to/skills
```

### 2.2 标准 MCP Client 配置（Claude Desktop / Cursor / Cherry Studio / Claude Code）

方式 A：推荐免装配置（通过 `uvx`，可运行 `cmipget mcp config` 直接生成）：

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

方式 B：固定到指定虚拟环境 Python，并注入共享数据池或缓存环境变量（可运行 `cmipget mcp config --command python` 查看当前解释器路径）：

```json
{
  "mcpServers": {
    "cmipget": {
      "command": "/path/to/.venv/bin/python",
      "args": ["-m", "cmipget.mcp_server"],
      "env": {
        "CMIPGET_LOCAL_ROOTS": "/public/CMIP7:/public/CMIP6",
        "CMIPGET_CACHE_DIR": "/home/user/.cache/cmipget"
      }
    }
  }
}
```

Claude Code CLI 一键注册命令示例：

```bash
claude mcp add cmipget -- uvx cmipget mcp
```

---

## 3. Agent 强制 5 步安全工作流

为防止幻觉编造 CMIP7 变量名、盲下数十 GB 数据或忽略撤回告警，Agent（无论走 MCP 还是 CLI `--json`）应严格遵守以下 5 步闭环：

| 步骤 | 目的 | MCP 工具 | CLI `--json` 命令 | 必须检查的返回字段 / 行为 |
|---|---|---|---|---|
| **1. 术语与跨代校验** | 翻译中英文词条，检查 `ssp245`/`Amon` 等跨代习惯 | `resolve_terms` | `cmipget check ... --json` | 不静默改写参数；保留原始 `hints` 提示用户 |
| **2. 在线可用性与检索** | 查真实可用模式，避免空跑 | `list_facets`, `search_datasets` | `cmipget facets ... --json`, `cmipget search ... --json` | 注意 `warnings`（多成员/branding/grid）、`notices`、`total_matched` |
| **3. 落盘预估与用户确认** | 评估文件数、总 GB、磁盘空间、本地复用 | `plan_download` | `cmipget plan ... --json` | 查看 `bytes_to_download`、`disk_ok`、`exceeds_limit`、`warnings`、`notices`；**严禁跳过体积确认直接下载大批量** |
| **4. 安全/后台执行** | 执行传输（大文件优先分片或后台任务） | `download_datasets` 或 `start_download_job` + `get_download_status` | `cmipget download ... --json`（或 `--background` + `jobs status`） | 先检查 `status` 是否为 `confirmation_required` 或 `insufficient_disk_space` |
| **5. 校验、巡检与汇报** | 核对 SHA-256、排查撤回/新版、汇报路径 | `verify_local_files`, `audit_local_files` | `cmipget verify <dir> --json`, `cmipget audit <dir> --json` | 报告 `manifest_path`、`ok`/`no_checksum`/失败数、溯源 `source` 与撤回状态 |

> **向用户汇报的最低信息清单**：输出目录与 `manifest.json` 路径、成功/跳过/失败文件数、SHA-256 校验情况（区分 `ok` 与 `no_checksum`）、非 STAC 溯源警告（如 `catalog_probe`、`guessed`、`cloud_zarr_*`），以及核心本地文件列表。

---

## 4. MCP 工具全览（12 个工具精确签名与说明）

所有 MCP 工具在 [src/cmipget/mcp_server.py](../src/cmipget/mcp_server.py) 定义，列表类型参数同时兼容 JSON 数组（`["tas", "pr"]`）与逗号分隔字符串（`"tas,pr"`）。

| MCP 工具名 | 关键参数与默认值 | 用途与返回说明 |
|---|---|---|
| `resolve_terms` | `terms`, `project='cmip7'`, `proxy=None`, `node='auto'` | 将中文/英文气候词条解析为精确 facet ID |
| `list_facets` | `project='cmip7'`, `fields=None`, `source_id`, `experiment_id`, `variable_id`, `frequency`, `realm`, `table_id`, `proxy=None`, `node='auto'` | 聚合统计 ESGF-NG 实时可用的模式/试验/变量/频率 |
| `search_datasets` | `project='cmip7'`, 全部查询条件, `years=None`, `one_member=False`, `probe_missing=False`, `require_complete=False`, `with_cell_measures=False`, `limit=50`, `node='auto'` | 搜索数据集并返回 `warnings`、`hints`、`notices` |
| `search_cloud_mirrors` | `provider='all'`, `project='cmip6'`, 过滤字段, `one_member=False`, `limit=50`, `refresh=False`, `proxy=None` | 搜索第三方 Pangeo GCS/AWS CMIP6 云 Zarr Store（**注：转存本地 NetCDF4 需通过 CLI `cmipget cloud download` 或 SDK 执行**） |
| `plan_download` | `output_dir='./cmip_data'`, 查询字段, `layout='compact'`, `max_total_gb=10.0`, `mirrors=None`, `local_roots=None`, `proxy=None`, `node='auto'` | 返回完整 `DownloadPlan`、复用统计与 `exceeds_limit` / `disk_ok` |
| `download_datasets` | 同 `plan_download` + `confirm_large=False`, `concurrency=4`, `segmented=False`, `segment_count=4`, `verify_checksum=True`, `solr_fallback=True` | 同步下载（会推送 MCP 进度日志）；超 `max_total_gb` 且未传 `confirm_large=True` 时只返回确认请求与 `plan` |
| `start_download_job` | 与 `download_datasets` 完全一致 | 启动非阻塞后台下载进程并立即返回 `status="started"` 与 `job`（含 `job_id`） |
| `get_download_status` | `job_id=None` | 传 `job_id` 返回单任务详情与完成后的 `report`；省略则返回全部后台任务列表 |
| `cancel_download_job` | `job_id`（必填） | 发送取消信号并保留 `.part` 断点文件 |
| `verify_local_files` | `path`, `local_roots=None` | 异步包装的离线 `manifest.json` 尺寸与 SHA-256 校验 |
| `audit_local_files` | `path`, `proxy=None`, `node='auto'` | 在线对照 ESGF-NG STAC 巡检撤回（`retracted`）与更新版本（`superseded`） |
| `export_download_list` | `output_dir='./cmip_data'`, `fmt='urls'`, `output_file=None`, 规划字段 | 生成并可选落盘 `urls`/`aria2c`/`wget`/`globus`/`opendap`/`kerchunk` |

---

## 5. CLI `--json` 协议与确定性状态码处理

使用 `--json` 时，所有输出均为合法单对象 JSON（错误走 stdout 结构化错误，CLI 退出码非 0），核心 `status` 字段含义如下：

| `status` 值 | 来源操作 | Agent 必须采取的动作 |
|---|---|---|
| `completed` | `download` / `cloud download` | 全部成功且无失败；继续运行 `verify --json` |
| `partial` | `download` / `cloud download` | 部分成功、部分失败（`failed > 0`）；汇报失败文件名与 `error`，可重新执行续传缺失文件 |
| `failed` | `download` / `cloud download` | 目标文件均失败；汇报首个文件错误与 `notices`（如节点不可达或代理问题），不伪报成功 |
| `confirmation_required` | `download` / `cloud download` | 待下载体量超过 `max_total_gb`（默认 10 GB）或 Store 数超过 `--max-stores`（默认 5）；**立即停下来向用户确认体量**，获得同意后再传 `--yes` / `confirm_large=true` |
| `insufficient_disk_space` | `download` | 磁盘剩余空间不足（预留 100 MB 安全缓冲）；报告所需空间与剩余空间，请求更换 `--output` |
| `started` | `download --background` / `start_download_job` | 后台进程已启动；保存 `job.job_id` 并通过 `jobs status` / `get_download_status` 跟进 |
| `dry_run` | `download --dry-run` | 仅预览计划未写文件；向用户展示 `plan` |
| `no_matches` | `cloud download` | 未匹配到符合条件的云 Zarr Store；放宽查询条件或改查 ESGF STAC |
| `error` | 任意 CLI 命令 | 校验 `error` 字段并向用户明确说明原因（如代理格式非法、缺 `cmipget[cloud]` 依赖） |

此外，只要返回中出现以下数组，Agent 都不可忽略：
- `warnings`：多 `variant_label` / `branding_suffix` / `grid_label` 歧义，先向用户询问或用 `--one-member` / `-b` / `--grid` 收敛。
- `hints`：例如误把 `ssp245` 用于 CMIP7 时的推荐建议，展示给用户确认。
- `notices`：例如 `--complete` 剔除了哪些不完整模式、`--probe-missing` 包含 `sha256=null` 文件、SHA-256 冲突通知或未知大小估算提醒。

---

## 6. 大批量防超时与科研最佳实践

1. **避免超时**：预计需要下载 >2 GB 或 >10 个大文件时，**优先调用 `start_download_job`（或 CLI `--background`）**，避免 MCP 工具调用或单条 shell 命令超时中断。
2. **大文件提速**：单个 `.nc` >= 32 MB 时推荐传 `segmented=True` / `--segmented` 开启多段 HTTP Range 并发切片。
3. **成套多模式分析**：多实验/多变量联合下载时始终建议与 `--complete` 和 `--one-member` 联用；若后续需算全球加权平均或海冰/海洋面积积分，额外加上 `--with-cell-measures`。
4. **先本地池再远端**：如环境变量 `CMIPGET_LOCAL_ROOTS` 或用户提供了只读数据盘，始终传给 `local_roots` / `--local-root`。

---

## 7. 安全边界与信任模型

Agent 在代表用户运行 `cmipget` 时可依赖以下内置安全不变量：
- **默认体积安全闸门**：`10 GB`（ESGF）与 `5 stores`（Cloud Zarr）默认拦截。
- **不可信发现来源 SSRF 防护**：远端 STAC/Solr/THREDDS/云目录返回的 URL 强制校验 `http/https` 且阻止回环/私网/链路本地/云元数据地址，禁用盲目跨站重定向，并限制 XML/JSON 响应体上限；仅用户显式 `--mirror` 允许局域网/私网镜像。
- **路径与软链接逃逸防护**：落盘与读本地池前逐级校验 symlink 与路径边界，`manifest.json` 写相对路径。
- **后台凭据隔离**：含账号密码的 `--proxy` 不落盘进 `config.json`，仅经 `CMIPGET_WORKER_PROXY` 传给 worker 子进程。
