# cmipget AI Agent 与 MCP 接入指南

其他文档：[项目首页](../../README_zh.md) · [AI 提示词模板](prompts.md) · [中文使用手册](../guides/user-guide_zh.md) · [English Agent Guide](agent-guide.md)

## 目录

- [1. 三种接入方式对比](#1-三种接入方式对比)
- [2. 客户端安装与配置（Skill / MCP）](#2-客户端安装与配置skill--mcp)
- [3. Agent 推荐调用顺序（5 步）](#3-agent-推荐调用顺序5-步)
- [4. 24 个 MCP 工具参考](#4-24-个-mcp-工具参考)
- [5. CLI `--json` 状态字段说明](#5-cli---json-状态字段说明)
- [6. 大批量任务防超时与常用组合](#6-大批量任务防超时与常用组合)
- [7. 内置保护与网络限制](#7-内置保护与网络限制)
- [8. 常见异常与 Agent 决策表](#8-常见异常与-agent-决策表)

## 1. 三种接入方式对比

| 方式 | 适用客户端 | 特点 | 前置条件 |
|---|---|---|---|
| MCP Server (`cmipget mcp`) | Claude Desktop、Claude Code、Cursor、Cherry Studio、Antigravity | 直接暴露类型化参数，支持非阻塞 `start_download_job` 后台下载 | 客户端配置 JSON（可用 `uvx` 免安装） |
| Agent Skill + CLI `--json` | Claude Code、Codex、Cursor、Antigravity 等带终端的 Agent | 覆盖全部子命令（包括 `cmipget cloud download` 云端转存） | 本机可跑 `uvx cmipget` 或已 `pip install cmipget` |
| 提示词直接引导 | 任意能执行终端命令或读仓库的 Agent | 用户不用事先装 Skill 或配置 MCP，复制 [prompts.md](prompts.md) 中的模板即可使用 | 本机装有 `uv` 或 Python 3.10+ |

## 2. 客户端安装与配置（Skill / MCP）

### 2.1 安装内置 Skill（`cmipget-agent`）

软件包里自带与 [skills/cmipget-agent/SKILL.md](../../skills/cmipget-agent/SKILL.md) 同步的 Skill，可按目标客户端一键安装：

```bash
cmipget skill install --target agents       # ~/.agents/skills/cmipget-agent（默认）
cmipget skill install --target claude       # ~/.claude/skills/cmipget-agent
cmipget skill install --target codex        # ~/.codex/skills/cmipget-agent
cmipget skill install --target cursor       # ~/.cursor/skills/cmipget-agent
cmipget skill install --target antigravity  # ~/.gemini/antigravity/skills/cmipget-agent
cmipget skill install --target custom --dir /path/to/skills
```

### 2.2 MCP 客户端配置

**cmipget** · 在虚拟环境中执行以下命令，将生成的 JSON 放入 MCP 客户端配置。

```bash
# 安装 PyPI 正式版
python -m pip install "cmipget[science]"
# 如需从源码安装，在项目根目录改用以下命令
# python -m pip install ".[science]"
cmipget mcp config --command python --json
```

连接后可列出 24 个工具，或调用内置提示 `download_cmip_data`，传入 `request` 和可选的 `output_dir`。仅获取提示不会执行下载。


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
        "CMIPGET_ALLOWED_ROOTS": "/home/user/cmip_data:/public",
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

### 冻结计划与审批

查询进度时直接使用 `get_download_status`。已有清单可直接校验。只有新下载需要走完整流程。以下示例是 `plan_download` 的参数，路径按 MCP 所在机器解释。

```json
{
  "project": "cmip6", "source_id": ["ACCESS-CM2"], "experiment_id": ["historical"],
  "table_id": ["Amon"], "variable_id": ["tas"], "one_member": true,
  "output_dir": "./cmip_data", "freeze_plan": true
}
```

1. MCP 返回扁平计划和 `plan_id`。CLI `plan create` 的计划内容位于 `plan`。检查覆盖、磁盘、实际大小和歧义。
2. 经用户授权后，在同一机器、同一账户和同一 `CMIPGET_JOBS_DIR` 下执行 `cmipget plan approve PLAN_ID --json`。MCP 没有审批工具。仅在用户同意超限或未知大小时添加 `--yes`。
3. CLI 命令 `cmipget run PLAN_ID --json` 返回 `job.job_id`。传入 `plan_id` 调用 `run_approved_plan`，读取顶层 `job_id`。直接调用 `start_download_job` 会重新检索，成功后读取 `job.job_id`。
4. 暂停或取消前从 `get_download_status` 获取 `job.authorization.plan_sha256`。不要用 `plan_id` 代替。重试后跟踪新的任务 ID。

## 4. 24 个 MCP 工具参考

实现位于 [src/cmipget/mcp/tools.py](../../src/cmipget/mcp/tools.py)。所有 `list[str]` 参数既收 JSON 数组（`["tas", "pr"]`），也收逗号分隔字符串（`"tas,pr"`）。

| 工具名 | 主要参数与默认值 | 用途 |
|---|---|---|
| `resolve_terms` | `terms`, `project='cmip7'`, `proxy=None`, `node='auto'` | 解析中文/英文词条或拼写接近项 |
| `list_facets` | `project='cmip7'`, `fields=None`, `source_id`, `experiment_id`, `variable_id`, `frequency`, `realm`, `table_id`, `proxy=None`, `node='auto'` | 调用 ESGF-NG `/aggregate` 统计可用模式和变量 |
| `search_datasets` | `project='cmip7'`, 查询条件, `years=None`, `one_member=False`, `probe_missing=False`, `require_complete=False`, `with_cell_measures=False`, `limit=50`, `node='auto'` | 搜索数据集，并返回 `warnings`、`hints`、`notices` |
| `search_cloud_mirrors` | `provider='all'`, `project='cmip6'`, 过滤字段, `one_member=False`, `limit=50`, `refresh=False`, `proxy=None` | 搜索 Pangeo GCS / AWS CMIP6 云端 Zarr 索引（把 Zarr 切片导出为 NetCDF4 需走 CLI `cmipget cloud download` 或 Python SDK） |
| `manage_catalog` | `action`（`offline`/`refresh`/`cv`/`sync_cv`/`subscribe`/`subscriptions`/`check_subscriptions`）, `name=None`, 查询条件, `proxy=None`, `node='auto'` | 离线查缓存快照、增量刷新、同步/读取 WCRP 权威词表，或管理仅提醒不自动下载的新数据订阅 |
| `plan_download` | `requirements=None`, `freeze_plan=False`, `output_dir='./cmip_data'`, 查询条件, `layout='compact'`, `max_total_gb=10.0`, `mirrors=None`, `local_roots=None`, `proxy=None`, `node='auto'` | 计算 `DownloadPlan`、本地池复用数和磁盘检查 |
| `download_datasets` | 计划筛选条件（不含 `freeze_plan`） + `confirm_large=False`, `concurrency=4`, `segmented=False`, `segment_count=4`, `verify_checksum=True`, `solr_fallback=True` | 前台下载并上报 MCP 进度；超限且未传 `confirm_large=True` 时返回 `confirmation_required` 和 `plan` |
| `start_download_job` | 同上，默认 `segmented=True`，额外恢复五轮 | 启动独立后台下载进程，立即返回 `status="started"` 与 `job.job_id` |
| `get_download_status` | `job_id=None` | 传 `job_id` 返回单任务详情和完成后的 `report`，不传则列出所有任务 |
| `cancel_download_job` | `job_id`, `plan_sha256=None` | 有授权摘要时必须提供当前值，否则返回 `review_authorization`，任务保持不变。 |
| `prune_jobs` | `older_than_days=14.0`, `clean_orphans=False`, `dry_run=True` | 预览（`dry_run=True`）或清理已完成的历史任务目录及孤立 `.transfers/` |
| `verify_local_files` | `path`, `local_roots=None`, `validate_netcdf=False`, `plans=None`, `additional_paths=None`, `scientific=False`, `summary_only=False`, `issues_only=False`, `max_items=None` | 离线校验 `manifest.json` 里的文件大小与 SHA-256（支持大目录上下文裁剪） |
| `diagnose_download` | `path`, `summary_only=False`, `issues_only=False`, `max_items=None` | 查看队列、活跃分块、等待时间和吞吐量 |
| `repair_download` | `path`, `dry_run=True`, `confirm_large=False`, `validate_netcdf=False` | 核对磁盘和队列。检查计划并取得必要确认后传 `dry_run=False` 启动后台修复 |
| `audit_scientific_data` | `path`, `local_roots=None`, `summary_only=False`, `issues_only=False`, `max_items=None` | 在本地检查坐标、日历、时间连续性及模式覆盖情况，需要 `cmipget[science]` |
| `audit_local_files` | `path`, `proxy=None`, `node='auto'` | 联网比对 ESGF-NG STAC 排查撤回和更新版本 |
| `check_environment` | `path='.'`, `plan_id=None`, `offline=False` | 分层诊断本地存储、检索接口（STAC/Solr）、THREDDS 目录与文件 Range 链路 |
| `run_approved_plan` | `plan_id` | 仅执行已通过 CLI 审批的计划 |
| `control_download_job` | `job_id`, `plan_sha256`, `action` | 暂停、继续、重试或设置优先级 |
| `acquisition_report` | `path`, `plan_id=None` | 内容校验、科学审计和溯源 |
| `export_download_list` | `output_dir='./cmip_data'`, `fmt='urls'`, `output_file=None`, `batch_size`, `overwrite=False`, `solr_search=False`, `requirements`, 规划字段 | 生成 `csv`、`idm`、`urls`、`aria2c`、`wget`、`globus`、`opendap` 或 `kerchunk` 列表（默认不覆写已有文件） |
| `adopt_local_files` | `output_dir='./cmip_data'`, `urls_file=None`, `project='cmip6'`, `layout='compact'`, `compute_checksums=False`, `local_roots=None`, `mirrors=None` | 接管已有本地 NetCDF 目录或 URL 列表写入 `manifest.json` |
| `generate_citations` | `path`, `fmt='markdown'`（`markdown`/`bibtex`/`csv`/`json`）, `lock_output=None` | 导出论文可用的数据集与软件引用表，并可选生成确定性 `cmipget.lock` |
| `reproduce_lockfile` | `lockfile`, `output_dir='./cmip_data'`, `layout=None`, `max_total_gb=10.0`, `allow_retracted=False`, `freeze_plan=False`, `mirrors`, `local_roots`, `proxy`, `node` | 按 `cmipget.lock` 锁定的版本与校验和解析最新可用 ESGF 副本并生成安全下载计划 |

## 5. CLI `--json` 状态字段说明

带 `--json` 运行 CLI 时，命令会打印单个 JSON 对象（失败时也会输出结构化 JSON 错误并带非 0 退出码）。核心 `status` 字段对应处理如下：

| `status` 值 | 常见命令 | Agent 应对方式 |
|---|---|---|
| `completed` | `download` / `cloud download` | 目标文件全部完成（`failed == 0`），接着跑 `verify --json` |
| `completed_with_errors` | `download` / `cloud download` | 部分成功、部分失败（`failed > 0`），列出失败文件名和 `error`，提示重试 |
| `failed` | `download` / `cloud download` | 全部失败，报出具体报错与 `notices`（如代理或节点故障），不能汇报下载成功 |
| `confirmation_required` | `download` / `cloud download` | 体积超过 `max_total_gb`（默认 10.0 GB）或超过 `--max-stores`（默认 5），暂停并把数字发给用户确认，再传 `--yes` / `confirm_large=true` |
| `insufficient_disk_space` | `download` | 剩余磁盘空间不足（含 100 MiB 预留缓冲），报出所需和剩余空间并请求更换 `--output` |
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
- 单个 `.nc` 文件 >= 32 MiB 时加上 `--segmented` / `segmented=True`，对限速节点通常提速明显。
- 需要严格对齐多个试验或变量（如 `historical` + `scen7-m`）时，用 `--complete --one-member`；后续需要面积加权时补 `--with-cell-measures`。
- 若用户机器配置了 `CMIPGET_LOCAL_ROOTS` 或说明了已有公共目录，记得在规划与下载时传入 `--local-root` / `local_roots`。

## 7. 内置保护与网络限制

- 默认体积门槛：ESGF 下载默认 `10 GiB` 需二次确认，云端 Zarr 导出默认最多 `5 stores`。
- 传输层 DNS 绑定 SSRF 防护：来自远端 STAC、Solr、THREDDS 或云端目录的 URL 不仅校验 `http/https` 并阻止私网、回环、链路本地和云元数据字面 IP，还在实际建连阶段绑定解析结果，拦截指向非公网地址的域名与 DNS rebinding，仅允许同源重定向并限制响应体积。只有用户通过 `--mirror`、`mirrors.toml` 或 `export` 显式指定的地址才允许内网规则。若运行在 TUN fake-IP 透明代理（`198.18.0.0/15`）下，可显式传 `--proxy` 或设置 `CMIPGET_ALLOW_FAKE_IP=1`。
- 可选 MCP 目录白名单（`CMIPGET_ALLOWED_ROOTS`）：设置后（POSIX 用 `:` 分隔，Windows 用 `;` 分隔），所有 MCP 读写路径——包括 `output_dir`、清单、锁文件与 `local_roots`——都会限制在白名单目录内。
- 路径与软链接检查：落盘目标与本地池访问都会逐级检查软链接，禁止逃逸出指定目录，`manifest.json` 对输出目录内文件写相对路径。
- 代理凭据隔离：含账号密码的 `--proxy` 不会写进后台任务的 `config.json`，而是经 `CMIPGET_WORKER_PROXY` 环境变量传给子进程。

## 8. 常见异常与 Agent 决策表

| 异常信号 | 含义 | Agent 正确做法 |
|---|---|---|
| HTTP `429` / `503` 且有 `retry_at` | 节点处于单探针冷却恢复期 | 汇报预计恢复时间；**不要**强杀、取消或重复提交新任务 |
| `Cannot lock transfer queue` | 目标目录已有另一个活跃写入任务 | 调用 `get_download_status` / `diagnose_download` 查明原任务，严禁同目录双写 |
| ESGF 检索超时或节点故障 | STAC / Solr 暂不可达 | 先跑 `check_environment` 区分检索/目录/文件哪一层故障，并用 `manage_catalog(action="offline")` 查本地缓存 |
| 分段回退为单流 | 镜像节点拒绝 HTTP Range | 保持运行即可，引擎自动无损保留已下连续前缀，不要手动删 `.part` |

## 任务交接

用 `requirements` 指定 CSV，检查 `coverage` 每行的实际成员和状态。遇到 `incomplete_requirements` 时先修正缺项。通过 `get_download_status` 读取共享的 `authorization`、`runtime` 和 `handoff`。只取消用户指定的任务。MCP 取消时传入当前 `authorization.plan_sha256`。若返回 `review_authorization`，任务仍在运行。使用 `verify_local_files(path, plans=[...], additional_paths=[...], scientific=True)` 跨目录核验。

若 `run_approved_plan` 返回 `status="approval_required"`，请保留返回的 `plan_id` 并等待用户批准。此时尚未启动任务。
