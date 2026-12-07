# cmipget

[![CI](https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml/badge.svg)](https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/cmipget.svg)](https://pypi.org/project/cmipget/)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.24618867.svg)](https://doi.org/10.5281/zenodo.24618867)
[![Python](https://img.shields.io/pypi/pyversions/cmipget.svg)](https://pypi.org/project/cmipget/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![在线网页](https://img.shields.io/badge/在线网页-图文总览与实测-0071e3?style=flat)](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html?lang=zh)

`cmipget` 用于通过 ESGF-NG STAC 接口（`discovery.west.esgf.io` 与 `discovery.east.esgf.io`）检索并下载 CMIP7 与 CMIP6 气候模式数据，在同一个 Python 包里提供 Python SDK、CLI、MCP Server 和 Agent Skill（`cmipget-agent`），用来替代基于旧版 Solr 的 `acccmip6` 工作流。

[English Documentation (README.md)](README.md)

## 文档导航

| 手册 | 适用场景 | 链接 |
|---|---|---|
| **[图文总览与实测网页](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html?lang=zh)** | 图解工作流、跨镜像分段下载架构、ESGF 节点压测与快速上手（中/英切换；离线查看可下载 `docs/cmipget_overview.html`） | [在线网页](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html?lang=zh) · [HTML 源码](https://github.com/Radianjayjay/cmipget/blob/main/docs/cmipget_overview.html) |
| AI 提示词模板（中/英） | 直接复制发给 AI Agent 帮你搜和下数据 | [docs/prompts.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/prompts.md) |
| 人类使用手册（中文 / EN） | CLI、Python SDK、镜像、本地池、云端 Zarr 与常见问题 | [docs/user-guide_zh.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/user-guide_zh.md) · [docs/user-guide.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/user-guide.md) |
| AI Agent 与 MCP 指南（中文 / EN） | 客户端配置、12 个 MCP 工具说明与 `--json` 状态码 | [docs/agent-guide_zh.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/agent-guide_zh.md) · [docs/agent-guide.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/agent-guide.md) |
| 内置 Skill 与 CMIP6/7 对照表 | Agent 操作约定与新老字段映射 | [SKILL.md](https://github.com/Radianjayjay/cmipget/blob/main/skills/cmipget-agent/SKILL.md) · [cmip7-vs-cmip6.md](https://github.com/Radianjayjay/cmipget/blob/main/skills/cmipget-agent/references/cmip7-vs-cmip6.md) |

## 给 AI Agent 用（复制即用）

不想写命令的话，点下面代码块右上角复制，把 `[方括号]` 改成自己的变量、年份或路径，发给 Claude Code、Codex、Cursor、Antigravity 或 Cherry Studio 即可。其余场景（后台任务、共享盘复用、云端 Zarr 等共 8 套中英模板）见 [docs/prompts.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/prompts.md)。

1. 万能先查后下（CMIP7 / CMIP6）：

```text
帮我用 cmipget（仓库 https://github.com/Radianjayjay/cmipget ，PyPI: cmipget）找并下载 [CMIP7 historical、1990-2014 年、月平均地表气温 tas] 到 [./data]。有 MCP 工具优先调 MCP，否则用 `uvx cmipget ... --json`（参考仓库里的 skills/cmipget-agent/SKILL.md）。先跑 `check` 和 `search --one-member`（别偷偷替我改 CMIP6/CMIP7 试验名），再跑 `plan --json` 把模式数、文件数、总体积、剩余空间和 warnings/hints 发我确认；等我同意后再下（大文件加 `--segmented`），最后跑 `verify --json` 报出文件路径和 SHA-256 校验结果。
```

2. 历史 + 未来情景成套对齐并附带网格面积（`--complete` + `--with-cell-measures`）：

```text
用 cmipget 下载一套试验和变量对齐的数据到 [./data/ensemble]（[项目 cmip7，试验 historical,scen7-m,scen7-h，变量 tos，频率 mon，圈层 ocean，年份 1985-2100]）。打开 `--complete`、`--one-member` 和 `--with-cell-measures`（顺带下 `areacello`/`areacella`/`sftof`）。先跑 `plan --json` 告诉我留下来哪些完整模式以及总体积（超过 10 GB 先停下问我确认再传 `--yes`），下载时开 `--segmented`（体积大改走 `--background`），结束后跑 `verify --json`。
```

3. 投稿前复验本地文件与撤回检查：

```text
对本地目录 [./data] 跑一遍 `cmipget verify [./data] --json` 和 `cmipget audit [./data] --json`，检查 SHA-256 完整性、有没有被 ESGF 撤回（retracted）或已出更新版本（superseded），整理个结果表并附上需要重下的命令。
```

有终端的 Agent 可以直接跑 `uvx cmipget ... --json`，或者把内置 Skill 装进客户端目录：

```bash
pip install cmipget
cmipget skill install --target agents   # 可选：agents | claude | codex | cursor | antigravity | custom
```

MCP 客户端运行 `cmipget mcp config` 即可生成配置（12 个工具参数见 [docs/agent-guide_zh.md](https://github.com/Radianjayjay/cmipget/blob/main/docs/agent-guide_zh.md)）：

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

## 主要功能

- 同时支持 CMIP7 与 CMIP6：默认查 `cmip7`（`MIP-DRS7`、`variable_branding_suffix`、`region`），`-p cmip6` 切到 CMIP6（`table_id`），`-p all` 同时查两代数据。
- 只提示不私自改写：在 CMIP7 查询里输入 `ssp245` 或 `Amon` 时，会通过 `hints` 给出对应的 `scen7-m`、`frequency=mon` + `realm=atmos` 建议；内置中文和英文常见气候词条解析（例如“地表气温”对应 `tas`，“高排放”对应 `scen7-h`/`ssp585`）。
- 先规划再下载：先估算文件数、总 GB、剩余磁盘空间，并在 `warnings` 里标出多成员、多 `branding_suffix` 或多网格歧义（`--one-member` 自动优选 `r1i1p1f1`）；超过 10 GB 的批量下载默认需要确认。
- 断点续传与校验：异步并发下载、`.part` HTTP `Range` 续传、原子移动落盘，以及对照 STAC `file:checksum` 校验 SHA-256；大文件可用 `--segmented` 开启多段 Range 并发下载。
- 多源回退与溯源：`host_stats.json` 跨会话记录节点成功率与速度；CMIP6 支持通过传统 ESGF Solr 查找同校验和或同 `tracking_id` 的副本（`--solr-fallback`）；支持 `--mirror` / `mirrors.toml` 自定义镜像、`--local-root` 复用只读公共盘、`--complete` 成套筛选、`--with-cell-measures` 附带静态网格、可选 `--probe-missing` 扫描 THREDDS 与时间缺口（清单内标为无校验来源）、`cmipget audit` 线上撤回检查，以及 Pangeo GCS/AWS CMIP6 云端 Zarr 搜索和 NetCDF4 导出（`cmipget cloud`，需 `cmipget[cloud]`）。
- 清单校验、后台任务与列表导出：输出目录维护带文件锁的相对路径 `manifest.json` 供离线 `cmipget verify`；支持 `--background` 后台作业；支持导出 `urls`、`aria2c`、`wget`、`globus`、`opendap`、`kerchunk` 清单。

## 安装

```bash
pip install cmipget
# 如需把 Pangeo GCS/AWS 云端 Zarr 转存为本地 NetCDF4：
pip install "cmipget[cloud]"
# 或用 uvx 免安装直接运行：
uvx cmipget --help
```

## CLI 常用命令

保留了类似 `acccmip6` 的短参数（`-m`、`-e`、`-v`、`-f`、`-r`、`-yr`、`-rlzn`），所有命令均支持 `--json`：

```bash
# 1. 解析中英文词条并检查参数
cmipget check "地表气温" "高排放" -p cmip7

# 2. 查看 ESGF-NG 线上可用的模式、试验与变量计数
cmipget facets -p cmip7 -v tas

# 3. 检索数据集
cmipget search -p cmip7 -e historical -v tas -f mon --one-member

# 4. 预览文件数、体积、磁盘空间与歧义警告
cmipget plan -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon -yr 1990-2014

# 5. 下载（大文件可加 --segmented 开启多段 Range）
cmipget download -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon --one-member --segmented

# 6. 大批量放后台运行
cmipget download -o ./cmip_data -p cmip6 -e ssp245 -v tas -t Amon --one-member --yes --background
cmipget jobs list

# 7. 本地校验、线上撤回检查与导出下载列表
cmipget verify ./cmip_data
cmipget audit ./cmip_data
cmipget export --format aria2c --out-file cmip.aria2 -p cmip7 -e historical -v tas -f mon

# 8. 第三方 Pangeo GCS/AWS CMIP6 云端 Zarr 搜索与切片导出
cmipget cloud search -v tos -e historical -t Omon --one-member
cmipget cloud download -v tos -e historical -t Omon -m CanESM5 -yr 2000-2014 --provider gcs --max-stores 1 -o ./cmip_data
```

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
print(f"Files: {plan.files_to_download}, Bytes: {plan.bytes_to_download}")

report = client.download_sync(
    plan,
    config=DownloadConfig(concurrency=4, segmented=True, segment_count=4),
)
print(client.verify("./cmip_data"))
```

## 引用

如果在科研工作中使用了 `cmipget`，可按下面信息引用（详见 [CITATION.cff](CITATION.cff)）：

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

MIT，详见 [LICENSE](LICENSE)。
