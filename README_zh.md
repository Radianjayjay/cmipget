<h1 align="center">
  <img src="docs/figures/cmipget.png" width="96" height="96" alt=""><br>
  cmipget
</h1>

<p align="center">检索 CMIP7 和 CMIP6 气候模式数据，下载前核对范围与磁盘空间，下载后逐一校验 NetCDF 文件。</p>

<p align="center">
  <a href="https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html?lang=zh"><img src="docs/figures/overview-zh.svg" alt="项目总览与实测" width="136" height="40"></a>
  &nbsp;
  <a href="https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=zh"><img src="docs/figures/demo-zh.svg" alt="下载中心演示" width="152" height="40"></a>
</p>

<p align="center">
  <a href="https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Radianjayjay/cmipget/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/cmipget/"><img alt="PyPI" src="https://img.shields.io/badge/PyPI-cmipget-blue.svg"></a>
  <a href="https://doi.org/10.5281/zenodo.24618867"><img alt="DOI" src="https://zenodo.org/badge/DOI/10.5281/zenodo.24618867.svg"></a>
  <a href="https://pypi.org/project/cmipget/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/cmipget.svg"></a>
  <a href="LICENSE"><img alt="License: MITNC" src="https://img.shields.io/badge/License-MITNC-blue.svg"></a>
</p>

<p align="center">
  <a href="https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=zh">下载中心演示</a> ·
  <a href="docs/guides/user-guide_zh.md">使用手册</a> ·
  <a href="docs/agents/agent-guide_zh.md">Agent &amp; MCP</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="README.md">English</a>
</p>

<p align="center">
  <a href="https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html?lang=zh">
    <img src="docs/figures/hero-overview-zh.png" alt="cmipget CMIP6 Oday tos 2,031 个文件真实验收曲线与 ESGF-NG 传输链路" width="100%">
  </a>
</p>

<a id="性能与实测验证"></a>

## 传输效率与真实验收

**分段直接写入将下载耗时降低 53.2%、CPU 时间降低 73.8%、磁盘写入量降低 49.9%**，同时保留每个文件的落盘 SHA-256 完整回读校验。在真实的 **2,031 个文件、1.838 TB** CMIP6 逐日海表温度（`Oday/tos`，26 个模式、4 组试验）任务中，`cmipget` 接手剩余 502 个文件（1.465 TB）并完成 100% 校验验收。

![Linux 实测，分段直接写入耗时 0.868 秒、CPU 0.420 秒、写入 67.4 MB，旧版合并耗时 1.856 秒、CPU 1.602 秒、写入 134.6 MB；单流批量写入耗时 0.937 秒、CPU 0.324 秒，旧版耗时 1.386 秒、CPU 0.815 秒](docs/figures/performance-zh.svg)

上图为同一台 Linux 主机 64 MiB 校验下载的五次交替运行中位数（分段模式 4 并发）。两种模式均在落盘后完整回读校验 SHA-256。

<details>
<summary>查看完整基准表、ESGF 公网实测、万文件压力测试与复现命令</summary>

**Linux 进程资源实测** · 64 MiB 校验下载，16 KiB 分块经 HTTPX MockTransport 传输，含落盘 SHA-256 校验。详见[基准说明](docs/benchmarks/README.md)。

| 传输模式 | 引擎实现 | 耗时（秒） | CPU（秒） | 峰值 RSS（KiB） | 写入字节 | 写入调用 |
|---|---|---:|---:|---:|---:|---:|
| 分段下载（4 并发） | 直接写入 | **0.868** | **0.420** | 57,660 | **67,428,581** | **431** |
| 分段下载（4 并发） | 旧版合并 | 1.856 | 1.602 | 57,940 | 134,578,593 | 760 |
| 单流下载 | 批量写入 | **0.937** | **0.324** | 56,800 | 67,312,986 | **355** |
| 单流下载 | 旧版直写 | 1.386 | 0.815 | 57,740 | 67,321,409 | 618 |

```bash
python -m scripts.benchmark.bench_resources
python -m scripts.benchmark.bench_resources --segmented
```

**ESGF 公网实测** · 覆盖 CMIP7（`ACCESS-ESM1-6` STAC，18 个文件）与 CMIP6（`ACCESS-CM2` Solr 补查，1 个文件），全部 **19/19** 个 NetCDF 通过 SHA-256 与科学时间轴审计。分段暂停后复用 **21,853,360 字节**，零浪费字节；重复运行零新增文件传输。详见[验收记录](docs/validation/)。

**万文件队列压力测试** · 模拟 HTTP 落真实磁盘、16 并发：**10,000/10,000** 个文件全部通过 SHA-256 校验且零失败，重复运行全部跳过且零网络请求。

[在线查看 2,031 文件五轮修复回放与 ORNL 并发测速](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html?lang=zh#replay)

</details>

<a id="快速开始"></a>

## 快速开始

| 你想做什么 | 从这里开始 |
|---|---|
| 先体验下载中心，无需安装 | [打开离线交互下载中心演示](https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=zh) |
| 在浏览器里检索、规划并监控下载 | [启动本地 Web 下载中心](#本地-web-下载中心) |
| 在终端规划并校验 CMIP7 / CMIP6 数据 | [用命令行规划一次下载](#用命令行规划一次下载) |
| 在 Python 脚本或 Notebook 中调用 | [Python SDK](#python-sdk) |
| 让 AI 助手代查、规划并校验 | [复制提示词或接入 Skill / MCP](#ai) |
| 接手中断的下载或按 CSV 批量规划 | [进阶工作流](#进阶工作流) |

<a id="本地-web-下载中心"></a>

### 本地 Web 下载中心

需要 Python 3.10+，建议在虚拟环境中安装。`science` 扩展提供 NetCDF 科学审计支持。

```bash
# 安装 PyPI 正式版
python -m pip install "cmipget[science]"
# 如需从源码安装，在项目根目录改用以下命令
# python -m pip install ".[science]"
cmipget --version
cmipget dashboard ./cmip_data
```

在浏览器打开终端打印的完整链接（含本机控制密钥，请勿分享）。选「新建下载」核对覆盖范围与剩余空间，批准计划后启动传输。在「进行中 → 详情」查看实时速度与分段，在「异常与取消」一键重试，在「已完成」执行 SHA-256 本地校验或导出 HTML 报告。

<a id="用命令行规划一次下载"></a>

### 用命令行规划一次下载

查询 CMIP7 `ACCESS-ESM1-6` 的月平均近地面气温（`tas`）。年份用于筛选时间有交集的文件，实际下载的是完整文件。

```bash
cmipget plan create -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon \
  -b tavg-h2m-hxy-u --one-member -yr 2000-2014 -o ./cmip_data --json
```

先核对 `coverage`、`bytes_to_download`、`disk_ok`、`warnings`、`notices` 和 `hints`。将 `PLAN_ID` 替换为返回的 `plan_id`。仅在明确确认超限（默认 10 GiB）或未知大小时，才给 `plan approve` 加 `--yes`。

```bash
cmipget plan inspect PLAN_ID --json
cmipget plan approve PLAN_ID --json
cmipget run PLAN_ID --json
```

将 `JOB_ID` 替换为返回的 `job.job_id`，等后台任务结束后执行完整性与科学校验：

```bash
cmipget jobs status JOB_ID --json
cmipget verify ./cmip_data --json
cmipget audit ./cmip_data --scientific --json
```

<a id="python-sdk"></a>

### Python SDK

```python
from cmipget import CMIPClient, Query

query = Query(
    project="cmip6",
    source_id=["ACCESS-CM2"],
    experiment_id=["historical"],
    table_id=["Amon"],
    variable_id=["tas"],
    one_member=True,
)
plan = CMIPClient().plan_sync(query, output_dir="./cmip_data", max_total_gb=10)
print(plan.files_to_download, plan.bytes_to_download, plan.disk_ok, plan.exceeds_limit)
print(plan.warnings, plan.notices, plan.hints)
```

<a id="ai"></a>

### AI 助手

任选一段复制给 Codex、Cursor 或支持 Skill / MCP 的科研助手。

**先做计划再确认（CMIP6）**

```text
用 cmipget 查 CMIP6 的 ACCESS-CM2、historical、Amon、tas，每个模式一个成员。
只做计划，告诉我实际年份、文件数、大小和剩余磁盘空间，等我确认。
```

**多模式摸底（CMIP7）**

```text
用 cmipget 检索 CMIP7 historical 月均 tas（branding tavg-h2m-hxy-u），
覆盖 2000–2014 年且 --one-member。先汇总可用模式、成员编号和预计空间占用，暂不下载。
```

**核验与断点修复**

```text
运行 cmipget jobs list，并对 ./cmip_data 执行 repair --dry-run。
先列出缺失文件、校验不通过项或年份缺口，再决定是否重试。
```

<details>
<summary>可选安装 · 内置 Agent Skill 与本地 MCP 服务（19 个工具）</summary>

支持终端的助手可安装[内置 Skill](skills/cmipget-agent/SKILL.md)。MCP 客户端可用第二条命令生成当前 Python 环境对应的配置：

```bash
cmipget skill install --target agents
cmipget mcp config --command python --json
```

MCP 提供 19 个工具（含 `search_cloud_mirrors`）与 `download_cmip_data` 提示。冻结计划后，CLI 和 MCP 需使用同一台机器上的同一任务目录。详见 [Agent 指南](docs/agents/agent-guide_zh.md)与[提示词示例](docs/agents/prompts.md)。

</details>

## 如何选择下载方式

| 使用场景 | 建议方式 |
|---|---|
| 可视化检索、进度监控与导出科研报告 | `cmipget dashboard ./cmip_data` |
| 单连接限速的 ESGF 节点下载数 GB 大文件 | 分段直接写入（`--segmented`，大文件默认启用） |
| 上万个小文件或节点不支持 HTTP Range | 单流批量写入（自动回退） |
| 按需求表批量拉取多模式多试验 | `cmipget plan create --requirements needs.csv` |
| 绕过 ESGF 排队、从云端快速按需导出 | Pangeo Zarr 导出（`cmipget cloud download`，需 `[cloud]`） |
| 交由外部下载器（桌面或 HPC）执行 | `cmipget export`（`aria2c` / `IDM` / `wget`） |

<a id="进阶工作流"></a>

## 进阶工作流

<details>
<summary>按 CSV 需求清单规划多组试验并后台运行</summary>

```bash
cmipget plan create --requirements needs.csv -o ./cmip_data --json
cmipget plan inspect PLAN_ID --json
cmipget run PLAN_ID --background --json
```

</details>

<details>
<summary>接手中断任务并执行本地完整性校验</summary>

```bash
cmipget jobs list --json
cmipget repair ./cmip_data --dry-run --json
cmipget verify ./cmip_data --json
```

</details>

<details>
<summary>检索 Pangeo / 云端 Zarr 并导出为 NetCDF</summary>

安装 `cloud` 扩展（`pip install "cmipget[cloud]"`）后，检索可用云端镜像并直接导出 NetCDF：

```bash
cmipget cloud search -p cmip6 -e historical -v tos -t Oday --json
cmipget cloud download -p cmip6 -m ACCESS-CM2 -e historical -v tas -t Amon -o ./cmip_data --json
```

</details>

## 核心能力速览

- **CMIP7 与 CMIP6 联合检索**　优先查询 ESGF-NG STAC，CMIP6 指定模式与变量时 STAC 失败或零命中自动补查 Solr；内置试验、变量表与 branding 语义提示（[CMIP7 与 CMIP6 对照](skills/cmipget-agent/references/cmip7-vs-cmip6.md)）。
- **先规划、后审批的安全流程**　冻结清单、预检剩余空间与容量阈值（默认 10 GiB），多 GB 传输前显式确认。
- **高可靠分段直写引擎**　预分配区间直接落盘，消除合并写放大；调整分段数仍保留既有断点；严格遵守 HTTP 429 `Retry-After` 冷却期，落盘后完整校验 SHA-256。
- **完整性与科学审计**　对照清单验证 SHA-256，检查 NetCDF 时间轴缺年缺月与混合网格，支持导出 HTML / JSON / CSV 报告。

**文档导航**：[项目总览](https://radianjayjay.github.io/cmipget/docs/cmipget_overview.html?lang=zh) · [下载中心演示](https://radianjayjay.github.io/cmipget/docs/download_preview.html?lang=zh) · [使用手册](docs/guides/user-guide_zh.md) · [Agent 指南](docs/agents/agent-guide_zh.md) · [项目架构](docs/development/architecture.md) · [更新日志](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md)

---

## 引用方式

如果在科研工作中使用了 `cmipget`，请按以下信息引用（详见 [CITATION.cff](CITATION.cff)）：

> Ren, J. (2026). *cmipget: Agent-ready CMIP7 and CMIP6 climate model data downloader* [Computer software]. [Zenodo](https://doi.org/10.5281/zenodo.24618867)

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

<details>
<summary>作者信息</summary>

- **作者**：任杰（Jie Ren），中国科学院南海海洋研究所 / 中国科学院大学。
- **Email**：`renjie22@mails.ucas.ac.cn`
- **ORCID**：[0009-0000-2806-6771](https://orcid.org/0009-0000-2806-6771) · **ResearchGate**：[Jie Ren](https://www.researchgate.net/profile/Jie-Ren-126)

</details>

<p align="center">
  <a href="https://github.com/Radianjayjay/cmipget">
    <img src="docs/figures/star-wave-zh.svg" width="560" alt="点亮 Star 关注 cmipget">
  </a>
</p>

## 开源协议

采用 [MIT + NO CLAUDE 许可证（MITNC-1.0）](LICENSE)。第 2 条列明对 Anthropic 及相关方的限制和独立用户的权利。下载的气候数据仍适用其原有许可。

<details>
<summary>Agent Guide · 供 AI 编程与科研助手速查的操作约定</summary>

1. **先规划后下载**：启动任何传输前必须检查 `plan --json`（`bytes_to_download`、`disk_ok`、`exceeds_limit`、`warnings`、`notices`、`hints`）。
2. **尊重确认与空间保护**：遵守 `confirmation_required` 与 `insufficient_disk_space`；超过 10 GiB 或存在多个成员/网格歧义时须先征询用户。
3. **大任务走后台并复验**：多 GB 传输使用 `start_download_job`（MCP）或 `--background`（CLI），完成后务必运行 `verify --json`（安装 `science` 后运行 `audit --scientific --json`）。
4. **完整工作流**：详见 [`skills/cmipget-agent/SKILL.md`](skills/cmipget-agent/SKILL.md) 与 [`docs/agents/agent-guide_zh.md`](docs/agents/agent-guide_zh.md)。

</details>
