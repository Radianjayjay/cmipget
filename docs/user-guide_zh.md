# cmipget 完整中文使用手册（人类研究者与运维指南）

> **快速导航**：[项目首页](../README_zh.md) · [一键复制 AI 提示词](prompts.md) · [AI Agent 与 MCP 接入指南](agent-guide_zh.md) · [English User Guide](user-guide.md)

## 目录

- [1. 安装与运行方式](#1-安装与运行方式)
- [2. CMIP7 vs CMIP6 核心差异与从 acccmip6 迁移](#2-cmip7-vs-cmip6-核心差异与从-acccmip6-迁移)
- [3. CLI 全命令详解](#3-cli-全命令详解)
- [4. 目录布局、manifest.json 与数据溯源](#4-目录布局manifestjson-与数据溯源)
- [5. 进阶能力：镜像、本地共享池、代理与多段加速](#5-进阶能力镜像本地共享池代理与多段加速)
- [6. Python SDK 完整用法](#6-python-sdk-完整用法)
- [7. 环境变量与配置文件速查表](#7-环境变量与配置文件速查表)
- [8. 常见问题排错（FAQ）](#8-常见问题排错faq)

---

## 1. 安装与运行方式

`cmipget` 为纯 Python 包（`py3-none-any`，支持 Python `>=3.10`），不依赖 Rust 或系统 C 编译工具链。

### 1.1 标准安装（ESGF-NG 检索 + 下载 + CLI + Python SDK + MCP + Skill）

```bash
pip install cmipget
```

核心安装包已自带 `httpx`、`pydantic`、`typer`、`rich`、`mcp`，安装后立即可用全部 CLI、SDK 与 MCP Server。

### 1.2 免安装运行（`uvx`）

如果机器装有 [uv](https://docs.astral.sh/uv/)，可不污染全局环境直接运行：

```bash
uvx cmipget --help
uvx cmipget search -p cmip7 -e historical -v tas -f mon --one-member
```

### 1.3 可选扩展 `cmipget[cloud]`（第三方 Pangeo GCS / AWS 云端 Zarr 转存）

如需用 `cmipget cloud download` 直接把 Google Cloud 或 AWS 上的 Pangeo CMIP6 Zarr 切片导出为本地 NetCDF4（无需安装额外系统库时也可仅用 `cmipget cloud search`）：

```bash
pip install "cmipget[cloud]"
```

> 说明：`cmipget[cloud]` 依赖 `xarray>=2025.1`、`zarr>=2.16`、`aiohttp>=3.11`、`fsspec`、`gcsfs`、`s3fs`、`h5netcdf`、`cftime`；若仅在 Python 3.10 安装，pip 会自动解析兼容版本的 `zarr` 2.x 与 `typer`。

### 1.4 配套安装 Agent Skill 或生成 MCP 配置

```bash
cmipget skill install --target agents      # 支持 agents | claude | codex | cursor | antigravity | custom
cmipget mcp config                         # 输出标准 MCP Server JSON（uvx / python / cmipget）
```

---

## 2. CMIP7 vs CMIP6 核心差异与从 acccmip6 迁移

`cmipget` 原生围绕 **ESGF-NG STAC API** 构建，同时支持 **CMIP7 (`MIP-DRS7`)**、**CMIP6** 及跨代检索（`-p all`）。完整对照表也内置在 [CMIP7 vs CMIP6 速查表](../skills/cmipget-agent/references/cmip7-vs-cmip6.md)。

### 2.1 元数据模型关键变化

| 概念 | CMIP6 | CMIP7 (`MIP-DRS7`) | `cmipget` 处理方式 |
|---|---|---|---|
| MIP Table | `table_id`（如 `Amon`、`Omon`、`day`） | 已移除；拆分为 `frequency` + `realm` + `variable_branding_suffix` | CMIP7 用 `-f` / `-r` / `-b`；CMIP6 用 `-t` |
| 情景命名 | `ssp119`、`ssp126`、`ssp245`、`ssp370`、`ssp585` | `scen7-vl`、`scen7-l`、`scen7-m`、`scen7-ml`、`scen7-h`（以及 `esm-*`、`scen7-ln`、`SSP2-com-CMIP7`） | 传入 `ssp245` 等用于 CMIP7 时会在 `hints` 中提醒，**绝不静默篡改** |
| 变量细分 | `variable_id` + `table_id` 唯一确定 | `variable_id` + `variable_branding_suffix`（如 `tas` + `tavg-h2m-hxy-u`） | 若未指定 `-b`，`search`/`plan` 会产生 `warnings` 提醒多 branding |
| 区域维 | 不在 DRS 字段中 | 原生含 `region`（如 `glb`、`nh`、`sh`、`grl`、`ata`、`30S-90S`） | 支持 `--region` |
| 成员标识 | `variant_label` / `member_id`（如 `r1i1p1f1`） | `variant_label` | 支持 `-rlzn` / `--variant` 与 `--one-member` |

### 2.2 常用 CMIP6 → CMIP7 情景映射提示

| 排放路径档位 | CMIP6 `experiment_id` | CMIP7 `experiment_id`（浓度驱动 / 排放驱动） |
|---|---|---|
| 历史试验 | `historical`, `esm-hist` | `historical`, `esm-hist` |
| 极低排放 | `ssp119` | `scen7-vl`, `esm-scen7-vl` |
| 低排放 | `ssp126` | `scen7-l`, `esm-scen7-l`, `scen7-ln`, `esm-scen7-ln` |
| 中等排放 | `ssp245` | `scen7-m`, `esm-scen7-m`, `SSP2-com-CMIP7`, `esm-SSP2-com-CMIP7` |
| 中高排放 | `ssp370` | `scen7-ml`, `esm-scen7-ml` |
| 高排放 | `ssp585` | `scen7-h`, `esm-scen7-h` |

### 2.3 类 `acccmip6` 短参数别名

老用户可直接沿用熟悉的短参数（均支持重复传参或逗号分隔多值，如 `-m CESM2,CanESM5` 或 `-m CESM2 -m CanESM5`）：

- `-p` / `--project`：`cmip7`（默认）、`cmip6`、`all`
- `-m` / `--model`：模式名 `source_id`
- `-e` / `--experiment`：试验名 `experiment_id`
- `-v` / `--variable`：变量名 `variable_id`
- `-f` / `--frequency`：时间频率（如 `mon`、`day`、`hr`、`1hr`、`3hr`、`6hr`、`yr`、`fx`）
- `-r` / `--realm`：圈层（如 `atmos`、`ocean`、`land`、`seaIce`、`aerosol`）
- `-b` / `--branding`：CMIP7 `variable_branding_suffix`（如 `tavg-h2m-hxy-u`）
- `-t` / `--table`：CMIP6 `table_id`（如 `Amon`、`Omon`）
- `-yr` / `--years`：年份区间（如 `2015-2100` 或单年 `2020`，同时按文件名时间跨度精确裁剪文件列表）
- `-rlzn` / `--variant`：成员标签（如 `r1i1p1f1`）

### 2.4 为什么只提示不静默替换？

气候研究中 `ssp245` 与 `scen7-m` 并非完全等价的辐射强迫，且不同 `variable_branding_suffix` 代表不同的高度/空间平均或测量定义。因此 `cmipget` 采用 **“明确告警 + 候选提示，但忠实执行用户指定条件”**：你可以随时用 `cmipget check` 先翻译确认，再决定具体查询条件。

---

## 3. CLI 全命令详解

所有核心命令均支持 `--json` 输出结构化 JSON，且均支持 `--node auto|west|east` 与 `--proxy <url>`。

### 3.1 `cmipget check` — 中英文术语解析与跨代校验

把中文或英文自然语言（如 `"地表气温"`、`"海表温度"`、`"高排放"`）解析成标准字段，并检查跨代习惯误用或拼写问题：

```bash
cmipget check "地表气温" "高排放" -p cmip7
cmipget check -p cmip7 -e ssp245 -t Amon -v tas --json
```

常见内置词条：`地表气温`→`tas`、`降水`→`pr`、`海表温度`→`tos`、`海表盐度`→`sos`、`海平面高度`→`zos`、`海平面气压`→`psl`、`位势高度`→`zg`、`纬向风`→`ua`、`经向风`→`va`、`比湿`→`huss`、`相对湿度`→`hurs`、`海冰密集度`→`siconc`。

### 3.2 `cmipget facets` — 查看在线可用字段统计

直接查询 ESGF-NG `/aggregate` 聚合接口，列出目前真正有数据发布的模式、试验、变量与频率：

```bash
cmipget facets -p cmip7 -v tas
cmipget facets -p cmip6 -e ssp245 -t Amon --fields source_id,experiment_id --json
```

关键选项：`--fields`（逗号分隔或重复传参）、`-p`（`cmip7` / `cmip6`）、`-m/-e/-v/-f/-r/-t`。

### 3.3 `cmipget search` — 检索数据集（支持 `--complete`、`--with-cell-measures`）

```bash
cmipget search -p cmip7 -e historical -v tas -f mon --one-member
cmipget search -p cmip6 -e historical,ssp585 -v tos -t Omon --one-member --complete --with-cell-measures
```

核心选项：
- `--one-member`：按 `(source_id, experiment_id, variable_id)` 分组挑选单个成员（优先 `r1i1p1f1`，否则选成员号最小者；CMIP7 在缺 `r1i1p1f1` 时同时保证同一组内成员稳定）。
- `--complete`：针对多试验/多变量查询，过滤掉未能完整覆盖所有 `experiment_id × variable_id` 组合的 `(source_id, variant_label)` 组；配合 `--limit` 时，按完整组数量上限计数。
- `--with-cell-measures`：自动附带静态网格面积与陆海掩膜变量（大气 `areacella`/`sftlf`，海洋 `areacello`/`sftof`），且静态变量不混入主变量的歧义告警。
- `--probe-missing`：**显式开启** THREDDS `catalog.xml` 补充扫描与时间序列缺口文件名推测（未在 STAC 注册的结果会在 `notices` 告警并标注 `source="catalog_probe"` 或 `"guessed"`、`sha256=null`）。
- `-yr` / `--years`：按年份筛选文件并精确剔除范围外的年度切片 `.nc` 文件。
- `--limit`：最多返回条数（默认 `50`；开启 `--complete` 时表示完整组上限）。

### 3.4 `cmipget plan` — 下载预估与安全检查

正式下载前先算清文件数、待下载字节数、可用磁盘空间、本地已存在跳过数、本地池复用数与全部歧义警告：

```bash
cmipget plan -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon -yr 1990-2014 --one-member
```

额外选项：
- `-o / --output`：输出目录（默认 `./cmip_data`）。
- `--layout`：`compact`（默认）、`drs`、`flat`（详见第 4 节）。
- `--max-gb`：安全体积确认阈值（默认 `10.0` GB；超限会把 `exceeds_limit` 设为 `true`）。
- `--mirror`：临时指定镜像 URL 或前缀重写规则。
- `--local-root`：指定只读本地 CMIP 目录进行比对复用。

### 3.5 `cmipget download` — 下载执行与加速控制

```bash
# 常规下载（推荐大文件加 --segmented）
cmipget download -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon --one-member --segmented

# 大批量直接确认并转入后台运行
cmipget download -o ./cmip_data -p cmip6 -e ssp245 -v tas -t Amon --one-member --yes --background --segmented
```

核心控制选项：
- `--concurrency`：并发文件数（默认 `4`，范围 `1..32`）。
- `--segmented / --no-segmented`：是否开启大文件多段 HTTP `Range` 并发切片（默认关闭）。
- `--segments`：单文件分片连接数（默认 `4`，范围 `2..16`）。
- `--segment-min-mb`：启用分片的最小文件体积（默认 `32` MB；小文件走单连接避免握手开销）。
- `--solr-fallback / --no-solr-fallback`：CMIP6 主节点失效时是否启用传统 ESGF Solr 校验级副本回退（默认开启，必须匹配 SHA-256 或 `tracking_id`）。
- `--max-gb` / `--yes`：默认 `10.0` GB 拦截阈值；超限未加 `--yes` 时不会下载，JSON 模式返回 `status="confirmation_required"`。
- `--dry-run`：只生成并展示计划，不写入文件（JSON 模式返回 `status="dry_run"`）。
- `--background`：将任务写入本地作业目录并启动独立后台进程立即返回 `job_id`。
- `--verify / --no-verify`：下载时是否按 `file:checksum` 校验 SHA-256（默认开启）。

### 3.6 `cmipget jobs` — 后台任务管理

```bash
cmipget jobs list --json
cmipget jobs status <job_id> --json
cmipget jobs cancel <job_id> --json
```

作业元数据默认存放在 `~/.cmipget/jobs`（可通过 `CMIPGET_JOBS_DIR` 覆盖）。目录内使用 `.job.lock` 与 `worker.lock` 串行化状态与取消竞态；取消运行中的作业会保留 `.part` 临时分片，下次同目录执行可断点续传。

### 3.7 `cmipget verify` 与 `cmipget audit` — 离线校验与在线撤回巡检

```bash
cmipget verify ./cmip_data --json
cmipget verify ./cmip_data --local-root /public/cmip_pool --json
cmipget audit ./cmip_data --json
```

- `verify`：读取 `<dir>/manifest.json` 逐文件离线比对文件大小与 SHA-256，返回状态：`ok`、`missing`、`size_mismatch`、`checksum_mismatch`、`no_checksum`。若复用过本地共享池文件，需传入相同的 `--local-root` 或环境变量 `CMIPGET_LOCAL_ROOTS`。
- `audit`：读取 `manifest.json` 联网查询 ESGF-NG STAC 最新版本与撤回状态，返回：`current`、`superseded`、`retracted`、`unindexed`、`cloud_mirror`、`error`。**投稿或最终分析前强烈建议运行一次 `audit`。**

### 3.8 `cmipget export` — 导出外部下载器 / 传输清单

```bash
cmipget export --format aria2c --out-file cmip.aria2 -p cmip7 -e historical -v tas -f mon --one-member
cmipget export --format wget --out-file download.sh -p cmip7 -e historical -v tas -f mon
```

支持 6 种格式：`urls`、`aria2c`、`wget`（带原子 `.part` 与可选 SHA-256 校验脚本）、`globus`、`opendap`、`kerchunk`。

### 3.9 `cmipget cloud` — 第三方 Pangeo GCS / AWS CMIP6 云端 Zarr 镜像

```bash
# 搜索 GCS / AWS 云端可用 Zarr Store（元数据索引会缓存到缓存目录，加 --refresh 强制更新）
cmipget cloud search -v tos -e historical -t Omon --one-member --provider all

# 按年份切片转存为本地 NetCDF4（需提前 pip install "cmipget[cloud]"）
cmipget cloud download -v tos -e historical -t Omon -m CanESM5 -yr 2000-2014 --provider gcs --max-stores 1 -o ./cmip_data
```

关键注意事项：
- 云端镜像当前仅覆盖 **CMIP6**（Pangeo/AWS/GCS 第三方转制数据，**不与 ESGF 原始 NetCDF 按字节完全一致，且无 ESGF SHA-256**，记录在 `manifest.json` 中会标注 `source="cloud_zarr_gcs"` 或 `"cloud_zarr_aws"`）。
- `cloud download` 默认安全限制最多导出 `--max-stores 5`，超限需传 `--yes` 或提高 `--max-stores`。

### 3.10 `cmipget mcp` 与 `cmipget skill`

```bash
cmipget mcp                                # 通过 stdio 启动 MCP Server
cmipget mcp config --command uvx           # 输出 uvx 版 MCP 客户端 JSON
cmipget mcp config --command python        # 输出当前 Python 解释器路径版 JSON
cmipget skill show                         # 在终端打印内置 SKILL.md
cmipget skill install --target antigravity # 安装到 ~/.gemini/antigravity/skills/cmipget-agent
cmipget skill install --target custom --dir ./my_skills
```

---

## 4. 目录布局、`manifest.json` 与数据溯源

### 4.1 三种 `--layout` 目录结构

| Layout | 示例落盘路径 | 适用场景 |
|---|---|---|
| `compact`（默认） | `<out>/<project>/<experiment_id>/<variable_id>/<source_id>/<filename>.nc` | 目录层级短，便于快速浏览各模式文件 |
| `drs` | `<out>/<asset.local_path>`（保留 ESGF 原始 DRS 多级目录，如无 `local_path` 回退 `compact`） | 与原有 ESGF / 集群 DRS 目录树完全对齐 |
| `flat` | `<out>/<filename>.nc` | 单变量快速脚本批处理 |

> 路径安全不变量：无论采用哪种布局，`cmipget` 均会在落盘前对目标路径做逐级 symlink 越界检查，禁止 `..` 或软链接逃逸出输出目录。

### 4.2 `manifest.json` 与可移植性

每次 `download` 或 `cloud download` 会在输出目录写入 `manifest.json`（使用目录级文件锁保护并发读写，损坏时自动备份为 `manifest.json.corrupt.<ts>`）：
- 对本地下载到输出目录内的文件，`manifest.json` **统一记录相对路径**，因此整包拷贝或移动目录后 `cmipget verify <new_dir>` 仍可直接通过。
- 对通过 `--local-root` 复用的共享只读文件，`manifest.json` 会记录源路径和 `source="local_pool"`，并在 `verify` 时要求通过 `--local-root` 或 `CMIPGET_LOCAL_ROOTS` 授权访问。

### 4.3 `source` 数据溯源字段说明

| `source` 值 | 含义 | SHA-256 校验 |
|---|---|---|
| `stac` | 来自 ESGF-NG STAC 官方记录（含主节点及经 checksum/`tracking_id` 校验的 Solr 副本） | 有（除非极少数条目官方未填） |
| `local_pool` | 匹配并复用了 `--local-root` 已有本地文件（核对文件名 + 大小/校验和） | 同原始资产 |
| `catalog_probe` | `--probe-missing` 从节点 THREDDS `catalog.xml` 探测到的未入 STAC 文件 | 无（`null`） |
| `guessed` | `--probe-missing` 按相邻文件时间格式推算并经远端确认存在的缺口文件 | 无（`null`） |
| `cloud_zarr_gcs` / `cloud_zarr_aws` | 从 Pangeo GCS / AWS 云端 Zarr 切片导出并转为本地 NetCDF4 | 无（非原始 ESGF 二进制） |

---

## 5. 进阶能力：镜像、本地共享池、代理与多段加速

### 5.1 自定义镜像（`--mirror`、`CMIPGET_MIRRORS`、`mirrors.toml`）

镜像支持两种格式，并支持 `prefer:`（优先尝试，默认）与 `fallback:`（官方节点失败后回退）：

1. **前缀重写**：`https://src-host/thredds/fileServer=>https://mirror.example.edu/cmip`
2. **基址拼接（依赖资产 `local_path`）**：`fallback:http://10.10.0.5/esgf-mirror/`

命令行与环境变量：

```bash
cmipget download ... --mirror "prefer:https://esgf-data1.llnl.gov=>https://mirror.myuni.edu"
export CMIPGET_MIRRORS="fallback:http://10.10.0.5/esgf-mirror/"
```

配置文件默认路径 `${XDG_CONFIG_HOME:-~/.config}/cmipget/mirrors.toml`：

```toml
[[mirrors]]
match_prefix = "https://esgf-data1.llnl.gov/thredds/fileServer"
replace_prefix = "https://mirror.myuni.edu/esgf"
priority = "prefer"

[[mirrors]]
base_url = "http://10.10.0.5/cmip-mirror"
priority = "fallback"
```

> 注：显式配置的 `--mirror` 允许使用学校/实验室局域网与私网地址；而不可信的远端 STAC/Solr/THREDDS 自动发现链接会强制经过 SSRF 安全拦截，拒绝内网与元数据地址。

### 5.2 只读共享本地池（`--local-root` / `CMIPGET_LOCAL_ROOTS`）

在研究组服务器上避免重复拉取已有数据：

```bash
# 命令行指定多个本地只读目录
cmipget download -o ./exp_a -p cmip7 -e historical -v tas -f mon --local-root /public/CMIP7 --local-root /scratch/cmip_cache

# 或用环境变量（Linux/macOS 用冒号 : 分隔，Windows 用分号 ; 分隔）
export CMIPGET_LOCAL_ROOTS="/public/CMIP7:/scratch/cmip_cache"
```

### 5.3 跨会话节点健康度排名（`host_stats.json`）

`cmipget` 会自动在 `${CMIPGET_CACHE_DIR:-~/.cache/cmipget}/host_stats.json` 记录各 ESGF 数据节点的近期成功率、连续失败惩罚和 EWMA 下载速率，后续下载优先调度历史最快且健康的副本节点（`host_stats.json` 不含账号/凭据）。

### 5.4 HTTP/HTTPS/SOCKS 代理与后台任务凭据安全

```bash
cmipget search -p cmip7 -v tas --proxy http://127.0.0.1:7890
```

支持 `http://`、`https://`、`socks5://`、`socks5h://`。开启 `--background` 后台作业时，如 `proxy` 含用户名密码，**绝不会明文落盘到作业的 `config.json`**，而是仅通过环境变量 `CMIPGET_WORKER_PROXY` 传给后台子进程内存。

### 5.5 多段 HTTP Range 并发加速说明

部分 ESGF 数据节点会在服务端未主动声明 `Accept-Ranges: bytes` 时依然支持 `206 Partial Content`。开启 `--segmented` 后，对于超过 `--segment-min-mb`（默认 32 MB）的文件，`cmipget` 会发一个 `Range: bytes=0-0` 探测请求，确认返回 `206` 且 `Content-Range` 与期望体积一致后，按 `--segments`（默认 4）分片并发下载并写入同一占位文件。若服务端不支持或中途分片失败，会自动安全回退到单连接续传。

---

## 6. Python SDK 完整用法

`CMIPClient` 同时提供原生 `async` 接口与同步封装 `*_sync` 方法，便于嵌入脚本或 Jupyter Notebook。

### 6.1 同步完整流程示例

```python
from cmipget import CMIPClient, DownloadConfig, Query

client = CMIPClient(
    node="auto",
    local_roots=["/public/cmip_pool"],  # 可选：只读共享池
    mirrors=["fallback:http://10.10.0.5/cmip-mirror/"],  # 可选：镜像规则
)

# 1. 中英文术语解析与可用分面探索
terms = client.resolve_terms_sync(["地表气温", "高排放"], project="cmip7")
print("Resolved:", [(t.input_term, t.field, t.matches) for t in terms])

facets = client.facets_sync(project="cmip7", fields=["source_id", "experiment_id"])
print("Models:", len(facets.facets.get("source_id", [])))

# 2. 检索 + 规划
query = Query(
    project="cmip7",
    source_id=["ACCESS-ESM1-6"],
    experiment_id=["historical"],
    variable_id=["tas"],
    frequency=["mon"],
    years="2000-2014",
    one_member=True,
    require_complete=False,
    with_cell_measures=False,
)
plan = client.plan_sync(query, output_dir="./cmip_data", layout="compact", max_total_gb=10.0)
print(f"需下载: {plan.files_to_download} 个文件 ({plan.bytes_to_download / 1e9:.2f} GB), 磁盘充足: {plan.disk_ok}")

# 3. 执行多段并发下载
report = client.download_sync(
    plan,
    config=DownloadConfig(concurrency=4, segmented=True, segment_count=4, verify_checksum=True),
)
print(f"完成: {report.downloaded}, 跳过: {report.skipped}, 失败: {report.failed}")

# 4. 离线校验 + 在线撤回巡检 + 导出清单
verify_res = client.verify("./cmip_data")
audit_res = client.audit_sync("./cmip_data")
aria2_txt = client.export(plan, fmt="aria2c", output_path="./cmip_data/files.aria2")
print(f"Verify ok={verify_res.ok}/{verify_res.total}, Audit superseded={audit_res.superseded}")
```

### 6.2 异步与进度回调 / `PostProcessor` 钩子示例

```python
import asyncio
from pathlib import Path
from cmipget import CMIPClient, DownloadConfig, PlannedFile, Query

class LogPostProcessor:
    async def process(self, file_path: Path, item: PlannedFile) -> Path:
        print(f"已校验完成: {file_path.name} ({file_path.stat().st_size} B)")
        return file_path

def on_progress(filename: str, done_bytes: int, total_bytes: int | None) -> None:
    if total_bytes:
        print(f"  {filename}: {done_bytes * 100 / total_bytes:.1f}%")

async def main() -> None:
    async with CMIPClient(timeout=30.0) as client:
        q = Query(project="cmip6", experiment_id=["historical"], variable_id=["tos"], table_id=["Omon"], one_member=True)
        plan = await client.plan(q, output_dir="./cmip6_tos")
        report = await client.download(
            plan,
            config=DownloadConfig(segmented=True, segment_count=4),
            post_processor=LogPostProcessor(),
            on_progress=on_progress,
        )
        print("Downloaded:", report.downloaded)

asyncio.run(main())
```

### 6.3 SDK 调用后台作业与 Pangeo 云端镜像

```python
# 后台作业
job = client.start_job(plan, config=DownloadConfig(segmented=True))
status = client.get_job(job.job_id)
all_jobs = client.list_jobs()
# client.cancel_job(job.job_id)

# 云端 Zarr 搜索与 NetCDF4 导出（需安装 cmipget[cloud]）
cloud_res = client.search_cloud_sync(
    Query(project="cmip6", source_id=["CanESM5"], experiment_id=["historical"], variable_id=["tos"], table_id=["Omon"]),
    provider="gcs",
)
if cloud_res.stores:
    out_meta = client.download_cloud_store_sync(cloud_res.stores[0], output_dir="./cloud_out", years="2000-2014")
    print("Cloud NetCDF saved:", out_meta["dest_path"])
```

---

## 7. 环境变量与配置文件速查表

| 名称 | 默认值 | 作用说明 |
|---|---|---|
| `CMIPGET_CACHE_DIR` | `~/.cache/cmipget` | 存放跨会话节点测速统计 `host_stats.json` 与 Pangeo 云目录 CSV 缓存 |
| `CMIPGET_MIRRORS` | 未设置 | 逗号或换行分隔的镜像规则（优先级低于命令行 `--mirror` 与显式 `config_path`，高于默认 `mirrors.toml`） |
| `${XDG_CONFIG_HOME:-~/.config}/cmipget/mirrors.toml` | `~/.config/cmipget/mirrors.toml` | 全局默认镜像配置文件（`[[mirrors]]` 数组） |
| `CMIPGET_LOCAL_ROOTS` | 未设置 | 只读共享 CMIP 本地目录列表（POSIX 用 `:` 分隔，Windows 用 `;` 分隔） |
| `CMIPGET_JOBS_DIR` | `~/.cmipget/jobs` | `--background` 后台作业状态、日志、锁与下载计划存放目录 |
| `CMIPGET_WORKER_PROXY` | 内部使用 | 由主进程安全向后台 worker 子进程传递含凭据的代理 URL，避免写入磁盘 |

---

## 8. 常见问题排错（FAQ）

1. **检索结果为空（0 matched）怎么办？**
   - 先确认是否混淆了 CMIP7 与 CMIP6 参数：例如在 `-p cmip7`（默认）下传了 `-t Amon` 或 `-e ssp245`。请先跑 `cmipget check` 翻译并对照 `cmipget facets -p cmip7` 查看实时在线模式。
   - 若指定了 `-yr` 年份范围但全部文件被滤掉，检查是否该变量仅覆盖特定年代，或改用更宽时间段先做 `search`。
2. **下载被拦在 `10 GB` 安全提示？**
   - 这是刻意设计的防误操作护栏。确认无误后在 CLI 加上 `--yes` 或放宽 `--max-gb 50`（MCP 传 `confirm_large=True` 或增大 `max_total_gb`）。大批量建议顺便开启 `--background --segmented`。
3. **单个 ESGF 数据节点极慢或频繁卡死（`stall`）？**
   - `cmipget` 默认在速率低于 `20 KB/s` 持续 `30 s` 时自动熔断该连接，扣减该节点健康分并自动切换到下一个副本或节点（`-p cmip6` 默认还会启用 `--solr-fallback` 搜索校验一致的传统 Solr 副本）。
   - 对单个较大文件（≥32 MB）强烈建议加 `--segmented` 开启多段并发 Range。
   - 如果已知某地区节点拥堵，可用 `--node east` 切换备用发现节点。
4. **`verify` 提示复用文件被拒 / 需要 `--local-root`？**
   - 出于安全原因，指向 `output_dir` 外部只读共享池的记录不会允许 `verify` 无条件扫描任意磁盘路径；只需在验证时同样传入当时的 `--local-root /public/cmip_pool` 或设置 `CMIPGET_LOCAL_ROOTS` 即可。
5. **`--probe-missing` 下到的文件为何 `sha256` 是 `null` 且 `audit` 显示 `unindexed`？**
   - `--probe-missing` 仅扫描 STAC 元数据尚未收录的 THREDDS `catalog.xml` 或按年份规律推测缺口文件，ESGF-NG 官方索引中暂不存在其校验摘要，因此无法做 SHA-256 核验；建议后续等官方 STAC 入库后再跑 `cmipget audit` 复核并替换。
6. **`cmipget cloud download` 提示缺少依赖？**
   - 请运行 `pip install "cmipget[cloud]"` 安装 `xarray`、`zarr`、`gcsfs`、`s3fs`、`aiohttp`、`h5netcdf`、`cftime`。如果走本地代理访问 GCS，请确保代理同时传给 `--proxy` 或配置系统代理环境变量。
