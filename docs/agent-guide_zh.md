# cmipget AI Agent 与 MCP 接入指南

其他文档：[项目首页](../README_zh.md) · [AI 提示词模板](prompts.md) · [中文使用手册](user-guide_zh.md) · [English Agent Guide](agent-guide.md)

## 目录

- [1. 三种接入方式对比](#1-三种接入方式对比)
- [2. 客户端安装与配置（Skill / MCP）](#2-客户端安装与配置skill--mcp)
- [3. Agent 推荐调用顺序（5 步）](#3-agent-推荐调用顺序5-步)
- [4. 12 个 MCP 工具参考](#4-12-个-mcp-工具参考)
- [5. CLI `--json` 状态字段说明](#5-cli---json-状态字段说明)
- [6. 大批量任务防超时与常用组合](#6-大批量任务防超时与常用组合)
- [7. 内置保护与网络限制](#7-内置保护与网络限制)

## 1. 三种接入方式对比

| 方式 | 适用客户端 | 特点 | 前置条件 |
|---|---|---|---|
| MCP Server (`cmipget mcp`) | Claude Desktop、Claude Code、Cursor、Cherry Studio、Antigravity | 直接暴露类型化参数，支持非阻塞 `start_download_job` 后台下载 | 客户端配置 JSON（可用 `uvx` 免安装） |
| Agent Skill + CLI `--json` | Claude Code、Codex、Cursor、Antigravity 等带终端的 Agent | 覆盖全部子命令（包括 `cmipget cloud download` 云端转存） | 本机可跑 `uvx cmipget` 或已 `pip install cmipget` |
| 提示词直接引导 | 任意能执行终端命令或读仓库的 Agent | 用户不用事先装 Skill 或配置 MCP，复制 [prompts.md](prompts.md) 中的模板即可使用 | 本机装有 `uv` 或 Python 3.10+ |

## 2. 客户端安装与配置（Skill / MCP）

### 2.1 安装内置 Skill（`cmipget-agent`）

软件包里自带与 [skills/cmipget-agent/SKILL.md](../skills/cmipget-agent/SKILL.md) 同步的 Skill，可按目标客户端一键安装：

```bash
cmipget skill install --target agents       # ~/.agents/skills/cmipget-agent（默认）
cmipget skill install --target claude       # ~/.claude/skills/cmipget-agent
cmipget skill install --target codex        # ~/.codex/skills/cmipget-agent
cmipget skill install --target cursor       # ~/.cursor/skills/cmipget-agent
cmipget skill install --target antigravity  # ~/.gemini/antigravity/skills/cmipget-agent
cmipget skill install --target custom --dir /path/to/skills
```

### 2.2 MCP 客户端配置

使用 `uvx`（可通过 `cmipget mcp config` 直接生成）：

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

如果希望固定某个 Python 虚拟环境并预配本地数据池（可用 `cmipget mcp config --command python` 查看完整命令）：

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

在 Claude Code 中用命令添加：

```bash
claude mcp add cmipget -- uvx cmipget mcp
```

## 3. Agent 推荐调用顺序（5 步）

| 步骤 | 目标 | MCP 工具 | CLI `--json` | 需要检查的字段 / 动作 |
|---|---|---|---|---|
| 1. 核对术语 | 翻译中文/英文简称，查 CMIP6 与 CMIP7 命名差异 | `resolve_terms` | `cmipget check ... --json` | 不静默替用户改写参数；把 `hints` 展示给用户 |
| 2. 查可用性 | 确认当前 ESGF-NG 上实际有哪些模式和版本 | `list_facets`, `search_datasets` | `cmipget facets ... --json`, `cmipget search ... --json` | 留意 `warnings`（多成员/branding/grid）、`notices`、`total_matched` |
| 3. 先算体积 | 算清文件数、总 GB、剩余磁盘和本地池复用数 | `plan_download` | `cmipget plan ... --json` | 核对 `bytes_to_download`、`disk_ok`、`exceeds_limit`、`warnings`、`notices`，大批量先问用户 |
| 4. 下载数据 | 同步小批量，或后台跑大批量 | `download_datasets` 或 `start_download_job` + `get_download_status` | `cmipget download ... --json`（或 `--background` + `jobs status`） | 先处理 `confirmation_required` 与 `insufficient_disk_space` |
| 5. 校验与汇报 | 核对 SHA-256、排查撤回和更新版本 | `verify_local_files`, `audit_local_files` | `cmipget verify <dir> --json`, `cmipget audit <dir> --json` | 报告 `manifest_path`、`ok`/`no_checksum`/失败数、`source` 与 `audit` 结果 |

给用户的最终回复至少应写明：输出目录和 `manifest.json` 路径、下载/跳过/失败数、SHA-256 校验统计（区分 `ok` 和 `no_checksum`）、非 STAC 来源提醒（`catalog_probe`、`guessed`、`cloud_zarr_*`），以及本地文件路径。

## 4. 12 个 MCP 工具参考

实现位于 [src/cmipget/mcp_server.py](../src/cmipget/mcp_server.py)。所有 `list[str]` 参数既收 JSON 数组（`["tas", "pr"]`），也收逗号分隔字符串（`"tas,pr"`）。

| 工具名 | 主要参数与默认值 | 用途 |
|---|---|---|
| `resolve_terms` | `terms`, `project='cmip7'`, `proxy=None`, `node='auto'` | 解析中文/英文词条或拼写接近项 |
| `list_facets` | `project='cmip7'`, `fields=None`, `source_id`, `experiment_id`, `variable_id`, `frequency`, `realm`, `table_id`, `proxy=None`, `node='auto'` | 调用 ESGF-NG `/aggregate` 统计可用模式和变量 |
| `search_datasets` | `project='cmip7'`, 查询条件, `years=None`, `one_member=False`, `probe_missing=False`, `require_complete=False`, `with_cell_measures=False`, `limit=50`, `node='auto'` | 搜索数据集，并返回 `warnings`、`hints`、`notices` |
| `search_cloud_mirrors` | `provider='all'`, `project='cmip6'`, 过滤字段, `one_member=False`, `limit=50`, `refresh=False`, `proxy=None` | 搜索 Pangeo GCS / AWS CMIP6 云端 Zarr 索引（把 Zarr 切片导出为 NetCDF4 需走 CLI `cmipget cloud download` 或 Python SDK） |
| `plan_download` | `output_dir='./cmip_data'`, 查询条件, `layout='compact'`, `max_total_gb=10.0`, `mirrors=None`, `local_roots=None`, `proxy=None`, `node='auto'` | 计算 `DownloadPlan`、本地池复用数和磁盘检查 |
| `download_datasets` | 同 `plan_download` + `confirm_large=False`, `concurrency=4`, `segmented=False`, `segment_count=4`, `verify_checksum=True`, `solr_fallback=True` | 前台下载并上报 MCP 进度；超限且未传 `confirm_large=True` 时返回 `confirmation_required` 和 `plan` |
| `start_download_job` | 同 `download_datasets` | 启动独立后台下载进程，立即返回 `status="started"` 与 `job_id` |
| `get_download_status` | `job_id=None` | 传 `job_id` 返回单任务详情和完成后的 `report`，不传则列出所有任务 |
| `cancel_download_job` | `job_id`（必填） | 请求取消后台任务，保留 `.part` 文件便于后续续传 |
| `verify_local_files` | `path`, `local_roots=None` | 离线校验 `manifest.json` 里的文件大小与 SHA-256 |
| `audit_local_files` | `path`, `proxy=None`, `node='auto'` | 联网比对 ESGF-NG STAC 排查撤回和更新版本 |
| `export_download_list` | `output_dir='./cmip_data'`, `fmt='urls'`, `output_file=None`, 规划字段 | 生成 `urls`、`aria2c`、`wget`、`globus`、`opendap` 或 `kerchunk` 列表 |

## 5. CLI `--json` 状态字段说明

带 `--json` 运行 CLI 时，命令会打印单个 JSON 对象（失败时也会输出结构化 JSON 错误并带非 0 退出码）。核心 `status` 字段对应处理如下：

| `status` 值 | 常见命令 | Agent 应对方式 |
|---|---|---|
| `completed` | `download` / `cloud download` | 目标文件全部完成（`failed == 0`），接着跑 `verify --json` |
| `partial` | `download` / `cloud download` | 部分成功、部分失败（`failed > 0`），列出失败文件名和 `error`，提示重试 |
| `failed` | `download` / `cloud download` | 全部失败，报出具体报错与 `notices`（如代理或节点故障），不能汇报下载成功 |
| `confirmation_required` | `download` / `cloud download` | 体积超过 `max_total_gb`（默认 10.0 GB）或超过 `--max-stores`（默认 5），暂停并把数字发给用户确认，再传 `--yes` / `confirm_large=true` |
| `insufficient_disk_space` | `download` | 剩余磁盘空间不足（含 100 MB 预留缓冲），报出所需和剩余空间并请求更换 `--output` |
| `started` | `download --background` / `start_download_job` | 后台进程已启动，记下 `job.job_id` 并通过 `jobs status` / `get_download_status` 跟进 |
| `dry_run` | `download --dry-run` | 只生成了预览 `plan`，展示给用户看即可 |
| `no_matches` | `cloud download` | 云端没匹配到 Zarr Store，建议放宽筛选条件或改查 ESGF STAC |
| `error` | 任意 CLI 命令 | 提取 `error` 字段直接告知原因（例如代理 URL 格式错误或缺少 `cmipget[cloud]` 依赖） |

同时检查这三个列表字段，不为空时转达给用户：
- `warnings`：存在多个 `variant_label`、`branding_suffix` 或 `grid_label`，可询问用户或加 `--one-member` / `-b` / `--grid`。
- `hints`：如把 `ssp245` 传给 CMIP7 时的对照建议。
- `notices`：`--complete` 剔除的不完整模式清单、`--probe-missing` 包含无校验文件的提醒、SHA-256 冲突或缺少文件体积说明。

## 6. 大批量任务防超时与常用组合

- 预估总大小超过 ~2 GB 或包含较多文件时，优先调用 `start_download_job`（CLI 加 `--background`），避免前端工具调用超时。
- 单个 `.nc` 文件 >= 32 MB 时加上 `--segmented` / `segmented=True`，对限速节点通常提速明显。
- 需要严格对齐多个试验或变量（如 `historical` + `scen7-m`）时，用 `--complete --one-member`；后续需要面积加权时补 `--with-cell-measures`。
- 若用户机器配置了 `CMIPGET_LOCAL_ROOTS` 或说明了已有公共目录，记得在规划与下载时传入 `--local-root` / `local_roots`。

## 7. 内置保护与网络限制

- 默认体积门槛：ESGF 下载默认 `10 GB` 需二次确认，云端 Zarr 导出默认最多 `5 stores`。
- 远端发现链接的 SSRF 检查：来自远端 STAC、Solr、THREDDS 或云端目录的 URL 会校验 `http/https` 并阻止私网、回环、链路本地和云元数据地址，只允许同源重定向，并限制响应体积。只有用户自己通过 `--mirror`、`mirrors.toml` 或 `export` 传入的地址才允许内网规则。
- 路径与软链接检查：落盘目标与本地池访问都会逐级检查软链接，禁止逃逸出指定目录，`manifest.json` 对输出目录内文件写相对路径。
- 代理凭据隔离：含账号密码的 `--proxy` 不会写进后台任务的 `config.json`，而是经 `CMIPGET_WORKER_PROXY` 环境变量传给子进程。
