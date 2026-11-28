# cmipget

[![CI](https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml/badge.svg)](https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/cmipget.svg)](https://pypi.org/project/cmipget/)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24618867.svg)](https://doi.org/10.5281/zenodo.24618867)
[![Python](https://img.shields.io/pypi/pyversions/cmipget.svg)](https://pypi.org/project/cmipget/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**面向人类研究者与 AI Agent 的 CMIP7 / CMIP6 气候数据下载工具** —— 一套核心引擎，提供 **Python SDK**、**CLI**、**MCP Server** 与 **Agent Skill (`cmipget-agent`)** 四位一体入口。

直接对接新一代 **ESGF-NG STAC 接口**（`discovery.west.esgf.io` 与 `discovery.east.esgf.io`），用于替代基于旧版 Solr 的 `acccmip6`，同时覆盖 **CMIP7** 与 **CMIP6**。

[English Documentation (README.md)](README.md)

---

## 文档导航

| 手册名称 | 适用对象 | 链接 |
|---|---|---|
| **一键复制 AI 提示词手册（中/英）** | 不写代码、想直接复制发给 AI Agent 的研究者 | [docs/prompts.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/prompts.md) |
| **完整人类使用手册（中文 / EN）** | CLI、Python SDK、镜像、本地池、云端 Zarr 与排错 FAQ | [docs/user-guide_zh.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/user-guide_zh.md) · [docs/user-guide.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/user-guide.md) |
| **AI Agent 与 MCP 接入指南（中文 / EN）** | 客户端配置、12 个 MCP 工具与 `--json` 状态码契约 | [docs/agent-guide_zh.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/agent-guide_zh.md) · [docs/agent-guide.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/agent-guide.md) |
| **内置 Skill 与 CMIP7/CMIP6 对照表** | Agent 工作流规范与新老命名速查 | [SKILL.md](https://github.com/Radianjayjay/cmipget/blob/main/skills/cmipget-agent/SKILL.md) · [cmip7-vs-cmip6.md](https://github.com/Radianjayjay/cmipget/blob/main/skills/cmipget-agent/references/cmip7-vs-cmip6.md) |

---

## 零代码给 AI Agent 调用（一键复制提示词）

点击下方代码块右上角的 **复制** 按钮，把 `[方括号]` 内容改成你需要的变量、年份或保存路径，直接发给 **Claude Code、Codex、Cursor、Antigravity、Cherry Studio** 等任意 Agent 即可。更多进阶场景（后台任务、本地池复用、Pangeo 云端 Zarr 等共 8 套中英模板）见 [一键复制提示词手册 (`docs/prompts.md`)](https://github.com/Radianjayjay/cmipget/blob/main/docs/prompts.md)。

**1. 万能先查后下（CMIP7 / CMIP6 通用）**

```text
请使用 cmipget（仓库 https://github.com/Radianjayjay/cmipget ，PyPI: cmipget），优先调用 MCP 工具，否则用 `uvx cmipget ... --json`（遵循 skills/cmipget-agent/SKILL.md），帮我下载 [CMIP7 historical 试验、1990-2014 年、月平均地表气温 tas] 到 [./data]：
1. 先执行 `check` 与 `search`（加 `--one-member`），不要静默猜测参数。
2. 再执行 `plan --json`，把可用模式数、文件数、总 GB、磁盘剩余空间和 warnings/hints 发我确认。
3. 等我确认后再下载（大文件请开启 `--segmented`），完成后执行 `verify --json` 汇报文件路径与 SHA-256 校验结果。
```

**2. 科研成套多模式对齐（`--complete` + 网格面积 `--with-cell-measures`）**

```text
请用 cmipget 成套下载可用于多模式对比的数据到 [./data/ensemble]（[项目 cmip7，试验 historical,scen7-m,scen7-h，变量 tos，频率 mon，圈层 ocean，年份 1985-2100]）：
- 搜索和规划开启 `--complete`、`--one-member` 与 `--with-cell-measures`（附带 `areacello`/`areacella`/`sftof`）。
- 先跑 `plan --json` 汇报筛选后的完整模式名单与总体积（超过 10 GB 请停下等我确认后再传 `--yes`）。
- 正式下载开启 `--segmented`（体量大时用 `--background`），结束后跑 `verify --json`。
```

**3. 投稿前本地完整性复验与撤回/新版巡检**

```text
请对本地目录 [./data] 运行 `cmipget verify [./data] --json` 与 `cmipget audit [./data] --json`，检查 SHA-256 完整性、是否被 ESGF 撤回（retracted）或已发布新版（superseded），整理成表格并给出需要重下的命令。
```

- **终端型 Agent**：可通过 `uvx cmipget ... --json` 免安装调用，或一键安装内置 Skill：
  ```bash
  pip install cmipget
  cmipget skill install --target agents   # 支持 agents | claude | codex | cursor | antigravity | custom
  ```
- **MCP 客户端**：一键生成标准配置 JSON（完整 12 工具说明见 [docs/agent-guide_zh.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/agent-guide_zh.md)）：
  ```bash
  cmipget mcp config
  ```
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

---

## 核心特性

- **CMIP7 + CMIP6 双代统一**：默认 `project=cmip7`（原生支持 `MIP-DRS7`、`branding_suffix`、`region`），通过 `-p cmip6` 切换 CMIP6（支持 `table_id`），或 `-p all` 跨代对比检索。
- **跨代语义提示与中英文词表解析**：自动识别把 CMIP6 习惯用于 CMIP7 的情况（如 `ssp245`、`Amon`）并给出 CMIP7 对应建议（`scen7-m`、`frequency=mon + realm=atmos`），不偷偷静默替换；内置中英文常用气象变量与情景词表（如“地表气温”→`tas`、“高排放”→`scen7-h`/`ssp585`）。
- **两阶段安全防呆（`plan` → `download`）**：先预估文件数、总 GB、磁盘剩余空间，并标出多成员/多 `branding_suffix`/多网格歧义（`--one-member` 自动优选 `r1i1p1f1`）；MCP 与非交互下载默认限制 `10 GB` 上限，超限会拦截并等待确认。
- **高稳健下载内核**：
  - 异步并发、`.part` HTTP `Range` 断点续传、原子落盘，以及基于 STAC `file:checksum` 的 **SHA-256 自动校验**。
  - **大文件多段 HTTP Range 并发切片开关（`--segmented`）**：针对 ESGF 单连接限速的大 `.nc` 文件按字节分片并发下载。
  - **多源切换、本地池复用与可追溯补全**：跨会话持久化节点健康度与测速排名（`host_stats.json`）、West/East STAC + CMIP6 传统 Solr 校验级副本自动回退（`--solr-fallback`）、自定义镜像规则（`--mirror` / `~/.config/cmipget/mirrors.toml`）、只读共享数据池复用（`--local-root`）、`--complete` 多实验/变量成套过滤、`--with-cell-measures` 自动附带网格面积/掩膜、`--probe-missing` 显式目录/缺口探测（清单标注未校验来源）、`cmipget audit` 撤回与新版巡检，以及 Pangeo GCS/AWS CMIP6 云端 Zarr 检索与导出（`cmipget cloud search` / `cmipget cloud download`）。
  - 带目录文件锁的持久化 `manifest.json` 支持离线 `cmipget verify`；支持 `--background` 后台作业；支持导出 `urls`、`aria2c`、`wget.sh`、`globus`、`opendap`、`kerchunk` 清单。

---

## 安装

```bash
pip install cmipget
# 如需直接把 Pangeo GCS/AWS 云端 Zarr 转为本地 NetCDF4：
pip install "cmipget[cloud]"
# 或使用 uvx 免配置直接运行：
uvx cmipget --help
```

---

## CLI 快速上手

保留了类似 `acccmip6` 的短参数习惯（`-m`、`-e`、`-v`、`-f`、`-r`、`-yr`、`-rlzn`），所有命令均支持 `--json` 结构化输出：

```bash
# 1. 中英文自然语言词条解析与参数校验
cmipget check "地表气温" "高排放" -p cmip7

# 2. 查看 ESGF-NG 上当前真实的模式/试验/变量统计
cmipget facets -p cmip7 -v tas

# 3. 检索数据集
cmipget search -p cmip7 -e historical -v tas -f mon --one-member

# 4. 预览下载计划（文件数、体积、磁盘空间与歧义警告）
cmipget plan -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon -yr 1990-2014

# 5. 执行下载（大文件推荐加 --segmented 开启多段 Range 并发加速）
cmipget download -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon --one-member --segmented

# 6. 超大批量数据走后台任务
cmipget download -o ./cmip_data -p cmip6 -e ssp245 -v tas -t Amon --one-member --yes --background
cmipget jobs list

# 7. 本地 SHA-256 校验、在线撤回/新版巡检与导出外部清单
cmipget verify ./cmip_data
cmipget audit ./cmip_data
cmipget export --format aria2c --out-file cmip.aria2 -p cmip7 -e historical -v tas -f mon

# 8. 第三方 Pangeo GCS/AWS CMIP6 云端 Zarr 检索与按需转存
cmipget cloud search -v tos -e historical -t Omon --one-member
cmipget cloud download -v tos -e historical -t Omon -m CanESM5 -yr 2000-2014 --provider gcs --max-stores 1 -o ./cmip_data
```

---

## Python SDK 示例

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
print(f"待下载文件数: {plan.files_to_download}, 总大小: {plan.bytes_to_download} B")

report = client.download_sync(
    plan,
    config=DownloadConfig(concurrency=4, segmented=True, segment_count=4),
)
print(client.verify("./cmip_data"))
```

## 引用

如果在科研工作中使用了 `cmipget`，欢迎引用本软件（详见 [CITATION.cff](CITATION.cff)）：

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

## 作者

任杰（Jie Ren），中国科学院南海海洋研究所 / 中国科学院大学。

- Email: `renjie22@mails.ucas.ac.cn`
- ORCID: [0009-0000-2806-6771](https://orcid.org/0009-0000-2806-6771)
- ResearchGate: [Jie Ren](https://www.researchgate.net/profile/Jie-Ren-126)

## 开源协议

MIT — 详见 [LICENSE](LICENSE)。
