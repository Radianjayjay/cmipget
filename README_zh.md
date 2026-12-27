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

**分段直接写入把下载耗时降低了 58.7%、CPU 时间降低了 81.0%、磁盘写入量减少了 49.9%**，落盘后仍对每个文件完整回读校验 SHA-256。在一次真实的 CMIP6 逐日海表温度（`Oday/tos`）任务中（26 个模式、4 组试验，共 **2,031 个文件、1.838 TB**），`cmipget` 接手了剩余 502 个文件（1.465 TB），最终全部通过校验。

<p align="center">
  <img src="docs/figures/performance-zh.svg" alt="Linux 实测，分段直接写入耗时 0.766 秒、CPU 0.305 秒、写入 67.4 MB，旧版合并耗时 1.856 秒、CPU 1.602 秒、写入 134.6 MB；单流批量写入耗时 0.851 秒、CPU 0.308 秒，旧版耗时 1.386 秒、CPU 0.815 秒">
</p>

上图为同一台 Linux 主机 64 MiB 校验下载的五次交替运行中位数（分段模式 4 并发）。两种模式均在落盘后完整回读校验 SHA-256。

<details>
<summary>查看完整基准表、ESGF 公网实测、万文件压力测试与复现命令</summary>

**Linux 进程资源实测** · 64 MiB 校验下载，16 KiB 分块经 HTTPX MockTransport 传输，含落盘 SHA-256 校验。详见[基准说明](docs/benchmarks/README.md)。

| 传输模式 | 引擎实现 | 耗时（秒） | CPU（秒） | 峰值 RSS（KiB） | 写入字节 | 写入调用 |
|---|---|---:|---:|---:|---:|---:|
| 分段下载（4 并发） | 直接写入 | **0.766** | **0.305** | 60,512 | **67,374,869** | **196** |
| 分段下载（4 并发） | 旧版合并 | 1.856 | 1.602 | 57,940 | 134,578,593 | 760 |
| 单流下载 | 批量写入 | **0.851** | **0.308** | 57,336 | **67,308,842** | **160** |
| 单流下载 | 旧版直写 | 1.386 | 0.815 | 57,740 | 67,321,409 | 618 |

```bash
python -m scripts.benchmark.bench_resources
python -m scripts.benchmark.bench_resources --segmented
```

**ESGF 公网实测与 48 小时连续测试**：在隔离环境中安装 wheel 包，实测覆盖 CMIP7（`ACCESS-ESM1-6` STAC）和 CMIP6（`ACCESS-CM2` Solr 补查）的真实下载、SHA-256 校验、科学时间轴审计，以及 `cite → cmipget.lock → reproduce` 锁文件复现。分段暂停后复用了 **21,853,360 字节**，没有多余流量；重复运行零新增下载。在 NCI、CEDA、DKRZ 和 ORNL 节点连续运行 48 小时，**0 次 Worker 崩溃**、**0 次损坏写入**。详见[验收记录](docs/validation/)。

**自动化测试与万文件压测**：测试套件包含 **353 项离线测试和 1 项公网 ESGF 实测用例**，涵盖 Z3 形式化不变量证明、Hypothesis 性质测试、状态机恢复测试与严格 CSP 浏览器检查。在万文件队列压测（模拟 HTTP 写入真实磁盘、16 并发）中，**10,000/10,000** 个文件全部通过 SHA-256 校验，重跑直接跳过且零网络请求。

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

需要 Python 3.10+，建议在虚拟环境中安装（Conda / Mamba 用户可直接基于 [`environment.yml`](environment.yml) 创建环境）。`science` 扩展提供 NetCDF 科学审计支持。

```bash
# 安装 PyPI 正式版
python -m pip install "cmipget[science]"
# 如需从源码安装，在项目根目录改用以下命令
# python -m pip install ".[science]"
cmipget --version
cmipget dashboard ./cmip_data
```

用浏览器打开终端打印的完整链接（带有本机控制密钥，不要分享给他人）。点「新建下载」核对覆盖范围和剩余空间，批准后再启动下载。在「进行中 → 详情」看实时速度和分段，在「异常与取消」一键重试，在「已完成」做 SHA-256 校验或导出 HTML 报告。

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
用 cmipget（https://github.com/Radianjayjay/cmipget）查 CMIP6 的 ACCESS-CM2、historical、Amon、tas，每个模式一个成员。
只做计划，告诉我实际年份、文件数、大小和剩余磁盘空间，等我确认。
```

**多模式摸底（CMIP7）**

```text
用 cmipget（https://github.com/Radianjayjay/cmipget）检索 CMIP7 historical 月均 tas（branding tavg-h2m-hxy-u），
覆盖 2000–2014 年且 --one-member。先汇总可用模式、成员编号和预计空间占用，暂不下载。
```

**核验与断点修复**

```text
用 cmipget（https://github.com/Radianjayjay/cmipget）运行 cmipget jobs list，并对 ./cmip_data 执行 repair --dry-run。
先列出缺失文件、校验不通过项或年份缺口，再决定是否重试。
```

<details>
<summary>可选安装 · 内置 Agent Skill 与本地 MCP 服务（24 个工具）</summary>

支持终端的助手可安装[内置 Skill](skills/cmipget-agent/SKILL.md)。MCP 客户端可用第二条命令生成当前 Python 环境对应的配置：

```bash
cmipget skill install --target agents
cmipget mcp config --command python --json
```

MCP 提供 24 个工具（含 `search_cloud_mirrors`、`manage_catalog`、`prune_jobs`、`adopt_local_files`、`generate_citations` 与 `reproduce_lockfile`）与 `download_cmip_data` 提示。冻结计划后，CLI 和 MCP 需使用同一台机器上的同一任务目录。详见 [Agent 指南](docs/agents/agent-guide_zh.md)与[提示词示例](docs/agents/prompts.md)。

</details>

## 如何选择下载方式

| 使用场景 | 建议方式 |
|---|---|
| 可视化检索、进度监控与导出科研报告 | `cmipget dashboard ./cmip_data` |
| 单连接限速的 ESGF 节点下载数 GB 大文件 | 分段直接写入（`--segmented`，后台任务默认启用，单文件阈值由 `--segment-min-mb` 控制） |
| 上万个小文件或节点不支持 HTTP Range | 单流批量写入（自动回退） |
| 按需求表批量拉取多模式多试验 | `cmipget plan create --requirements needs.csv` |
| 离线查询缓存、同步 WCRP 词表与新数据发布提醒 | `cmipget catalog`（`offline` / `sync-cv` / `subscribe` / `check-subscriptions`） |
| 下载前排查 ESGF 节点连通性与限流状态 | `cmipget doctor --json`（分层诊断检索、目录与文件下载） |
| 绕过 ESGF 排队、从云端快速按需导出 | Pangeo Zarr 导出（`cmipget cloud download`，需 `[cloud]`） |
| 论文数据引用与可复现锁文件 | `cmipget cite` / `cmipget reproduce`（`cmipget.lock`） |
| 交由外部下载器（桌面或 HPC）执行 | `cmipget export`（`aria2c` / `IDM` / `wget`） |

<a id="进阶工作流"></a>

## 进阶工作流

<details>
<summary>按 CSV 需求清单规划多组试验并后台运行</summary>

```bash
cmipget plan create --requirements needs.csv -o ./cmip_data --json
cmipget plan inspect PLAN_ID --json
cmipget plan approve PLAN_ID --json
cmipget run PLAN_ID --json
```

</details>

<details>
<summary>接手中断任务、本地完整性校验与清理历史任务</summary>

```bash
cmipget jobs list --json
cmipget repair ./cmip_data --dry-run --json
cmipget verify ./cmip_data --json
cmipget jobs prune --dry-run --json
```

</details>

<details>
<summary>本地目录缓存、WCRP 词表同步与新数据发布提醒</summary>

检索结果默认本地缓存 6 小时（节点故障时自动回退旧缓存）。支持同步 WCRP 权威词表、离线查询缓存快照，以及仅通知、不自动下载的新数据发布提醒：

```bash
cmipget catalog sync-cv --json
cmipget catalog offline -p cmip7 -e historical -v tas --json
cmipget catalog subscribe cmip7-tas -p cmip7 -e historical -v tas --json
cmipget catalog check-subscriptions --json
```

</details>

<details>
<summary>分层诊断 ESGF 节点状态</summary>

分别检测检索接口（STAC/Solr）、THREDDS 目录 XML 与实际文件区间读取（`Range: bytes=0-0`）：

```bash
cmipget doctor --json
```

</details>

<details>
<summary>生成论文引用表与确定性复现锁文件</summary>

从已校验目录导出 BibTeX / Markdown / CSV 数据引用与带 SHA-256 锁定的 `cmipget.lock`，方便审稿人或合作者一键复现完全一致的数据集：

```bash
cmipget cite ./cmip_data --format bibtex --lock ./cmipget.lock
cmipget reproduce ./cmipget.lock -o ./repro_data --json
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

- **CMIP7 与 CMIP6 检索及目录缓存**：优先查 ESGF-NG STAC，CMIP6 零命中或失败时自动补查 Solr。同时提供 SQLite 加速的云端 Zarr 检索、6 小时本地缓存（断网或节点故障时可回退旧快照）、WCRP 官方词表同步，以及只通知、不自动下载的新数据提醒（[CMIP7 与 CMIP6 对照](skills/cmipget-agent/references/cmip7-vs-cmip6.md)）。
- **先规划后下载与分层排查**：下载前冻结清单、核对剩余空间与容量阈值（默认 10 GiB），大容量任务必须先确认。遇到慢节点或报错时，`cmipget doctor` 会把检索、目录和文件读取分开排查。
- **分段直写与限流恢复**：按区间直接写入目标文件，省去合并时的双倍写入；切回单流或调整分段数时仍保留已下前缀。遇到 HTTP 429/503 冷却后，只派单个连接试探恢复，不消耗排队文件的重试配额。传输层绑定 DNS 防护 SSRF，落盘后完整校验 SHA-256。
- **校验、科学审计与论文复现**：对照清单核验 SHA-256，检查 NetCDF 时间轴缺年缺月和混合网格；支持清理旧任务残留、导出 HTML/JSON/CSV 报告，以及生成 BibTeX 引用与 `cmipget.lock` 复现锁文件。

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

采用 [MIT + NO CLAUDE 许可证（MITNC-1.0）](LICENSE)。其中第 2 条约定了对 Anthropic 及相关方的限制，以及独立用户的权利。下载的气候数据本身仍沿用各自原有的许可协议。

<details>
<summary>Agent Guide · 供 AI 编程与科研助手速查的操作约定</summary>

1. **先规划后下载**：启动任何传输前必须检查 `plan --json`（`bytes_to_download`、`disk_ok`、`exceeds_limit`、`warnings`、`notices`、`hints`）。
2. **尊重确认与空间保护**：遵守 `confirmation_required` 与 `insufficient_disk_space`；超过 10 GiB 或存在多个成员/网格歧义时须先征询用户。
3. **大任务走后台并复验**：多 GB 传输使用 `start_download_job`（MCP）或 `--background`（CLI），完成后务必运行 `verify --json`（安装 `science` 后运行 `audit --scientific --json`）。
4. **完整工作流**：详见 [`skills/cmipget-agent/SKILL.md`](skills/cmipget-agent/SKILL.md) 与 [`docs/agents/agent-guide_zh.md`](docs/agents/agent-guide_zh.md)。

</details>
