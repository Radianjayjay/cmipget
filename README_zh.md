<h1 align="center">cmipget</h1>

<p align="center">检索 CMIP7 和 CMIP6 数据，下载前核对范围和磁盘空间，下载后验证每个 NetCDF 文件。</p>

<p align="center">
<a href="https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml/badge.svg"></a>
<a href="https://pypi.org/project/cmipget/"><img alt="PyPI" src="https://img.shields.io/badge/PyPI-cmipget-blue.svg"></a>
<a href="https://doi.org/10.5281/zenodo.24618867"><img alt="DOI" src="https://zenodo.org/badge/DOI/10.5281/zenodo.24618867.svg"></a>
<a href="https://pypi.org/project/cmipget/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/cmipget.svg"></a>
<a href="LICENSE"><img alt="License: MITNC" src="https://img.shields.io/badge/License-MITNC-blue.svg"></a>
</p>

<p align="center">
<a href="README.md">English</a> ·
<a href="https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html?lang=zh">项目介绍与实测</a> ·
<a href="https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=zh">下载中心预览</a> ·
<a href="docs/guides/user-guide_zh.md">使用手册</a> ·
<a href="docs/agents/agent-guide_zh.md">Agent & MCP</a> ·
<a href="docs/agents/prompts.md">提示词示例</a>
</p>

## 快速开始

**[下载中心预览](https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=zh)** · 用模拟数据体验暂停、继续和查看分段进度。查看自己的下载任务，请打开下方命令输出的本地链接。

**cmipget** · Python 3.10+。建议在虚拟环境中安装。`science` 提供 NetCDF 科学审计支持。

```bash
# 安装 PyPI 正式版
python -m pip install "cmipget[science]"
# 如需从源码安装，在项目根目录改用以下命令
# python -m pip install ".[science]"
cmipget --version
cmipget dashboard ./cmip_data
```

在浏览器打开终端打印的完整链接。它含本机控制密钥，请勿分享。选「新建下载」，填写检索条件，核对清单后批准并启动下载。在「进行中 → 详情」查看进度，在「异常与取消」重试。进入「已完成」后，可选「本地校验」核验 SHA-256，或选「科研报告」导出 HTML。

| 想做什么 | 从这里开始 |
|---|---|
| 查询哪些模式有数据 | `cmipget search -p cmip7 -e historical -v tas -f mon --one-member --json` |
| 按清单规划多组试验 | `cmipget plan create --requirements needs.csv -o ./cmip_data --json` |
| 接手中断的下载 | `cmipget jobs list --json`，先检查任务，再用 `cmipget repair ./cmip_data --dry-run --json` 预览 |
| 让助手代查或下载 | [安装 Skill 或接入 MCP](#ai) |

## 用命令行规划一次下载

查询 ACCESS-ESM1-6 的月平均近地面气温。年份用来筛选时间范围有交集的文件，实际下载的是完整文件。

```bash
cmipget plan create -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon \
  -b tavg-h2m-hxy-u --one-member -yr 2000-2014 -o ./cmip_data --json
```

先看 `plan.coverage`、`bytes_to_download`、`disk_ok`、`warnings`、`notices` 和 `hints`。磁盘不足或成员、网格不明确时先调整条件。以下命令中的 `PLAN_ID` 替换为返回的 `plan_id`。仅在确认超限（默认 10 GiB）或未知大小的下载后，才给 `plan approve` 加 `--yes`。

```bash
cmipget plan inspect PLAN_ID --json
cmipget plan approve PLAN_ID --json
cmipget run PLAN_ID --json
```

用 CLI 返回的 `job.job_id` 替换 `JOB_ID`。等后台任务结束，再运行后两条命令。

```bash
cmipget jobs status JOB_ID --json
cmipget verify ./cmip_data --json
cmipget audit ./cmip_data --scientific --json
```

**实测记录**：在[一次真实 ESGF 测试](docs/validation/)中，CMIP7 与 CMIP6 共 19 个文件通过 SHA-256 校验。暂停后复用了 21,853,360 字节，重复运行没有新增文件传输。

<a id="ai"></a>
## 让 AI 助手使用 cmipget

> 用 cmipget 查 CMIP6 的 ACCESS-CM2、historical、Amon、tas，每个模式一个成员。只做计划，告诉我实际年份、文件数、大小和剩余磁盘空间，等我确认。

能运行终端的助手可安装[内置 Skill](skills/cmipget-agent/SKILL.md)。MCP 客户端可用第二条命令生成当前 Python 环境对应的配置。两种接入方式任选其一。

```bash
cmipget skill install --target agents
cmipget mcp config --command python --json
```

MCP 提供 19 个工具和 `download_cmip_data` 提示。冻结计划后，CLI 和 MCP 必须使用同一台机器上的同一任务目录。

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

## 更多用法

- [CMIP7 与 CMIP6 对照](skills/cmipget-agent/references/cmip7-vs-cmip6.md)涵盖试验、变量表和 branding。CMIP6 指定模式与变量时，STAC 失败或零命中会补查 Solr。
- [使用手册](docs/guides/user-guide_zh.md)涵盖断点续传、镜像、共享目录复用、aria2c / IDM 导出和 Pangeo Zarr。云端导出需要 `cloud` 扩展。
- [Agent 指南](docs/agents/agent-guide_zh.md)说明任务交接、审批、异常处理和全部工具参数。

## 引用

如果在科研工作中使用了 `cmipget`，可按下面信息引用（详见 [CITATION.cff](CITATION.cff)）：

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

## 作者

任杰（Jie Ren），中国科学院南海海洋研究所 / 中国科学院大学。

- Email: `renjie22@mails.ucas.ac.cn`
- ORCID: [0009-0000-2806-6771](https://orcid.org/0009-0000-2806-6771)
- ResearchGate: [Jie Ren](https://www.researchgate.net/profile/Jie-Ren-126)

## 开源协议

采用 [MIT + NO CLAUDE（MITNC-1.0）](LICENSE)。第 2 条列明对 Anthropic 及相关方的限制和独立用户的权利。下载的气候数据仍适用其原有许可。

## 开发与测试

参阅[项目架构](docs/development/architecture.md)、[贡献指南](CONTRIBUTING.md)和[验收记录](docs/validation)。
