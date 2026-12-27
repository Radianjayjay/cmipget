# cmipget 中文使用手册

其他文档：[项目首页](../../README_zh.md) · [AI 提示词模板](../agents/prompts.md) · [AI Agent 与 MCP 指南](../agents/agent-guide_zh.md) · [English User Guide](user-guide.md)

## 目录

- [1. 安装与运行](#1-安装与运行)
- [2. CMIP7 与 CMIP6 差异和迁移说明](#2-cmip7-与-cmip6-差异和迁移说明)
- [3. CLI 命令参考](#3-cli-命令参考)
- [4. 目录布局、manifest.json 与文件来源](#4-目录布局manifestjson-与文件来源)
- [5. 镜像、共享本地池、代理与多段下载](#5-镜像共享本地池代理与多段下载)
- [6. Python SDK](#6-python-sdk)
- [7. 环境变量与配置文件](#7-环境变量与配置文件)
- [8. 常见问题](#8-常见问题)

## 1. 安装与运行

`cmipget` 是纯 Python 包（`py3-none-any`，需要 Python 3.10 及以上版本），不依赖 Rust 或 C 编译器。Conda / Mamba 用户也可直接使用根目录下的 [`environment.yml`](../../environment.yml) 创建环境。

### 1.1 标准安装

```bash
pip install cmipget
```

核心依赖（`httpx`、`pydantic`、`typer`、`rich`、`mcp`）会一并安装，装完就能跑 CLI、Python SDK 和 MCP 服务。

### 1.2 用 `uvx` 免安装运行

机器上如果装了 [uv](https://docs.astral.sh/uv/)，可以直接运行：

```bash
uvx cmipget --help
uvx cmipget search -p cmip7 -e historical -v tas -f mon --one-member
```

### 1.3 可选云端依赖 `cmipget[cloud]`

`cmipget cloud search` 不需要额外依赖；如果要用 `cmipget cloud download` 把 Pangeo GCS / AWS 上的 CMIP6 Zarr 切片保存成 NetCDF4，需要安装 `cloud` 扩展：

```bash
pip install "cmipget[cloud]"
```

这个扩展会安装 `xarray>=2025.1`、`zarr>=2.16`、`aiohttp>=3.11`、`fsspec`、`gcsfs`、`s3fs`、`h5netcdf` 和 `cftime`。在 Python 3.10 下 pip 会自动选择兼容的 `zarr` 2.x 与 `typer`。

### 1.4 安装 Agent Skill 或输出 MCP 配置

```bash
cmipget skill install --target agents      # 可选：agents | claude | codex | cursor | antigravity | custom
cmipget mcp config                         # 输出 MCP 客户端配置 JSON（可选 --command uvx | python | cmipget）
```

## 2. CMIP7 与 CMIP6 差异和迁移说明

`cmipget` 直接对接 ESGF-NG STAC 接口，默认查 `cmip7`，也支持 `-p cmip6` 和跨代检索 `-p all`。常用对照词条另外整理在 [cmip7-vs-cmip6.md](../../skills/cmipget-agent/references/cmip7-vs-cmip6.md)。

### 2.1 字段差异

| 概念 | CMIP6 | CMIP7 (`MIP-DRS7`) | 在 `cmipget` 中的对应参数 |
|---|---|---|---|
| MIP Table | `table_id`（例如 `Amon`、`Omon`） | 已取消，拆成 `frequency` + `realm` + `variable_branding_suffix` | CMIP7 用 `-f`、`-r`、`-b`；CMIP6 用 `-t` |
| 情景命名 | `ssp119`、`ssp126`、`ssp245`、`ssp370`、`ssp585` | `scen7-vl`、`scen7-l`、`scen7-m`、`scen7-ml`、`scen7-h`（另有 `esm-*`、`scen7-ln`、`SSP2-com-CMIP7`） | 在 `-p cmip7` 下传 `ssp245` 时会在 `hints` 里提示对应试验，不自动改写查询 |
| 变量区分 | `variable_id` + `table_id` | `variable_id` + `variable_branding_suffix`（如 `tas` + `tavg-h2m-hxy-u`） | 未指定 `-b` 时，若命中多种 branding，`warnings` 会给出提示 |
| 区域维 | 不在 DRS 里 | 原生含 `region`（如 `glb`、`nh`、`sh`、`grl`、`ata`、`30S-90S`） | 用 `--region` 过滤 |
| 集合成员 | `variant_label` / `member_id` | `variant_label` | 用 `-rlzn` / `--variant` 或 `--one-member` |

### 2.2 情景对应提示

| 排放档位 | CMIP6 `experiment_id` | CMIP7 `experiment_id`（浓度驱动 / 排放驱动） |
|---|---|---|
| 历史 | `historical`, `esm-hist` | `historical`, `esm-hist` |
| 极低 | `ssp119` | `scen7-vl`, `esm-scen7-vl` |
| 低 | `ssp126` | `scen7-l`, `esm-scen7-l`, `scen7-ln`, `esm-scen7-ln` |
| 中 | `ssp245` | `scen7-m`, `esm-scen7-m`, `SSP2-com-CMIP7`, `esm-SSP2-com-CMIP7` |
| 中高 | `ssp370` | `scen7-ml`, `esm-scen7-ml` |
| 高 | `ssp585` | `scen7-h`, `esm-scen7-h` |

### 2.3 兼容 `acccmip6` 的短参数

多值参数既可以写成逗号分隔（`-m CESM2,CanESM5`），也可以重复传多次（`-m CESM2 -m CanESM5`）：

- `-p` / `--project`：`cmip7`（默认）、`cmip6`、`all`
- `-m` / `--model`：模式 `source_id`
- `-e` / `--experiment`：试验 `experiment_id`
- `-v` / `--variable`：变量 `variable_id`
- `-f` / `--frequency`：频率，如 `mon`、`day`、`1hr`、`3hr`、`6hr`、`yr`、`fx`
- `-r` / `--realm`：圈层，如 `atmos`、`ocean`、`land`、`seaIce`、`aerosol`
- `-b` / `--branding`：CMIP7 `variable_branding_suffix`，如 `tavg-h2m-hxy-u`
- `-t` / `--table`：CMIP6 `table_id`，如 `Amon`、`Omon`
- `-yr` / `--years`：年份，如 `2015-2100` 或 `2020`，会按文件名时间跨度过滤掉无关年份分片
- `-rlzn` / `--variant`：成员号，如 `r1i1p1f1`

### 2.4 为什么只提示不自动改写查询

`ssp245` 和 `scen7-m` 的辐射强迫设计并不完全一样，不同的 `variable_branding_suffix` 也对应不同高度层或空间平均定义。因此 `cmipget` 把对照建议放到 `hints` 和 `warnings` 里，保留用户自己传入的检索条件。

## 3. CLI 命令参考

以下业务命令都支持 `--json`、`--node auto|west|east` 和 `--proxy <url>`。

### 3.1 `cmipget check`：术语解析与跨代校验

把中文或英文常见气候词条转成标准字段，并检查误把 CMIP6 参数用于 CMIP7 的情况：

```bash
cmipget check "地表气温" "高排放" -p cmip7
cmipget check -p cmip7 -e ssp245 -t Amon -v tas --json
```

常用内置词条包括：`地表气温`（`tas`）、`降水`（`pr`）、`海表温度`（`tos`）、`海表盐度`（`sos`）、`海平面高度`（`zos`）、`海平面气压`（`psl`）、`位势高度`（`zg`）、`纬向风`（`ua`）、`经向风`（`va`）、`比湿`（`huss`）、`相对湿度`（`hurs`）、`海冰密集度`（`siconc`）。

### 3.2 `cmipget facets`：查询线上字段统计

调用 ESGF-NG 的 `/aggregate` 接口，返回当前线上有数据的模式、试验、变量与频率统计：

```bash
cmipget facets -p cmip7 -v tas
cmipget facets -p cmip6 -e ssp245 -t Amon --fields source_id,experiment_id --json
```

常用参数：`--fields`（指定返回哪些字段）、`-p`（`cmip7` / `cmip6`）、`-m/-e/-v/-f/-r/-t`。

### 3.3 `cmipget search`：检索数据集

```bash
cmipget search -p cmip7 -e historical -v tas -f mon --one-member
cmipget search -p cmip6 -e historical,ssp585 -v tos -t Omon --one-member --complete --with-cell-measures
```

常用参数：
- `--one-member`：按 `(source_id, experiment_id, variable_id)` 分组挑选单个成员，优先选 `r1i1p1f1`，没有则取编号最小者。
- `--complete`：在查询多个试验或多个变量时，筛掉缺失任一 `experiment_id × variable_id` 组合的 `(source_id, variant_label)` 组；配合 `--limit` 时，按完整组数量上限截断。
- `--with-cell-measures`：自动附带静态网格面积和陆海掩膜变量（大气变量附带 `areacella`/`sftlf`，海洋变量附带 `areacello`/`sftof`），这些静态文件不会混入主变量的歧义告警。
- `--probe-missing`：扫描节点 THREDDS `catalog.xml` 并按相邻文件命名规律探测年份缺口；未入 STAC 索引的文件会在 `notices` 里标出，`source` 记为 `catalog_probe` 或 `guessed`，且 `sha256` 为 `null`。
- `-yr` / `--years`：按年份筛选出时间范围有重叠的文件。
- `--limit`：最多返回条数（默认 `50`）。

### 3.4 `cmipget plan`：预览文件数、体积与磁盘空间

```bash
cmipget plan -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon -yr 1990-2014 --one-member
```

常用参数：`-o / --output`（默认 `./cmip_data`）、`--layout`（`compact` / `drs` / `flat`）、`--max-gb`（确认阈值，默认 `10.0` GB）、`--mirror`、`--local-root`。

### 3.5 `cmipget download`：执行下载

```bash
# 常规下载（大文件可加 --segmented）
cmipget download -o ./cmip_data -p cmip7 -m ACCESS-ESM1-6 -e historical -v tas -f mon --one-member --segmented

# 大批量数据直接确认并放后台跑
cmipget download -o ./cmip_data -p cmip6 -e ssp245 -v tas -t Amon --one-member --yes --background --segmented
```

常用参数：
- `--concurrency`：同时下载的文件数（默认 `4`，范围 `1..32`）。
- `--segmented / --no-segmented`：大文件多段 HTTP `Range` 并发开关（前台默认关闭，后台默认开启）。
- `--segments`：单文件分段连接数（默认 `4`，范围 `2..16`）。
- `--segment-min-mb`：触发分段的最小文件大小（默认 `32` MB）。
- `--solr-fallback / --no-solr-fallback`：CMIP6 主链接下载失败时，是否从传统 ESGF Solr 查找具有相同 SHA-256 或 `tracking_id` 的副本（默认开启）。
- `--max-gb` 与 `--yes`：存在大小未知的文件，或待下载体积大于 `--max-gb`（默认 `10.0` GiB）且没传 `--yes` 时不会开始传输，`--json` 下返回 `status="confirmation_required"`。
- `--dry-run`：仅输出计划，不落盘（返回 `status="dry_run"`）。
- `--background`：在后台启动独立下载进程并立即返回 `job_id`。
- `--verify / --no-verify`：下载完成后是否校验 `file:checksum` SHA-256（默认开启）。

### 3.6 `cmipget jobs`：后台任务管理

```bash
cmipget jobs list --json
cmipget jobs status <job_id> --json
cmipget jobs cancel <job_id> --json
```

任务目录默认为 `~/.cmipget/jobs`（可用 `CMIPGET_JOBS_DIR` 修改），用 `.job.lock` 与 `worker.lock` 串行化状态写入和取消操作。取消任务后会保留 `.part` 临时文件，下次针对同一目录运行可继续断点续传。

### 3.7 `cmipget verify` 与 `cmipget audit`：离线校验与线上版本巡检

```bash
cmipget verify ./cmip_data --json
cmipget verify ./cmip_data --local-root /public/cmip_pool --json
cmipget audit ./cmip_data --json
```

- `verify`：离线读取 `<dir>/manifest.json` 校验文件大小和 SHA-256，返回状态为 `ok`、`missing`、`size_mismatch`、`checksum_mismatch`、`no_checksum`。如果之前用 `--local-root` 复用了公共目录里的文件，校验时也需要传对应的 `--local-root` 或设置 `CMIPGET_LOCAL_ROOTS`。
- `audit`：读取 `manifest.json` 联网查询 ESGF-NG STAC，检查数据是否已发布更新版本（`superseded`）或被撤回（`retracted`），返回 `current`、`superseded`、`retracted`、`unindexed`、`cloud_mirror`、`error`。

CMIP6 同时指定模式和变量时，STAC 返回空结果或请求失败会自动补查 Solr。使用 `--solr-search` 可在 STAC 有结果时也联合检索。在线审计在 STAC 查不到版本时按完整 CMIP6 数据集标识复查 Solr。同版本还需确认文件名和清单中已有的 SHA-256。索引缺失不能证明数据已撤回。

### 3.8 `cmipget cite` 与 `cmipget reproduce`：论文引用与确定性复现锁文件

从已校验的数据目录导出 BibTeX / Markdown / CSV 引用表以及锁定版本与 SHA-256 的 `cmipget.lock`，供论文致谢、审稿人核验或合作者一键复现完全一致的数据集：

```bash
cmipget cite ./cmip_data --format bibtex --lock ./cmipget.lock
cmipget cite ./cmip_data --format markdown -o ./citations.md
cmipget reproduce ./cmipget.lock -o ./repro_data --json
```

### 3.9 `cmipget export`：导出外部下载列表

```bash
cmipget export --format aria2c --out-file cmip.aria2 -p cmip7 -e historical -v tas -f mon --one-member
cmipget export --format wget --out-file download.sh -p cmip7 -e historical -v tas -f mon
```

支持 `urls`、`aria2c`、`wget`（生成带 `.part` 原子重命名和可移植 SHA-256 校验的 shell 脚本）、`globus`、`opendap`、`kerchunk` 六种格式。

### 3.10 `cmipget cloud`：第三方 Pangeo GCS / AWS 云端 Zarr

```bash
cmipget cloud search -v tos -e historical -t Omon --one-member --provider all
cmipget cloud download -v tos -e historical -t Omon -m CanESM5 -yr 2000-2014 --provider gcs --max-stores 1 -o ./cmip_data
```

Pangeo 云端镜像只包含 CMIP6 数据，属于第三方转制的 Zarr，内容与 ESGF 原始 NetCDF 不保证逐字节一致，也没有 ESGF SHA-256（在 `manifest.json` 中标记为 `cloud_zarr_gcs` 或 `cloud_zarr_aws`）。`cloud download` 默认限制每次最多导出 `--max-stores 5`，超出需传 `--yes` 或调高上限。索引文件会缓存在本地缓存目录，加 `--refresh` 可强制刷新。

### 3.11 `cmipget mcp` 与 `cmipget skill`

```bash
cmipget mcp                                # 以 stdio 方式启动 MCP Server
cmipget mcp config --command uvx           # 打印客户端配置 JSON（可选 uvx | python | cmipget）
cmipget skill show                         # 查看内置 SKILL.md
cmipget skill install --target antigravity # 安装到 ~/.gemini/antigravity/skills/cmipget-agent
cmipget skill install --target custom --dir ./my_skills
```

## 4. 目录布局、`manifest.json` 与文件来源

### 4.1 目录布局（`--layout`）

| 选项 | 本地文件路径 | 适用情况 |
|---|---|---|
| `compact`（默认） | `<out>/<project>/<experiment_id>/<variable_id>/<source_id>/<filename>.nc` | 目录层级较浅，方便按模型浏览 |
| `drs` | `<out>/<asset.local_path>`（资产缺少 `local_path` 时退回 `compact`） | 需要沿用 ESGF 原生 DRS 目录树时 |
| `flat` | `<out>/<filename>.nc` | 所有文件直接放同一目录下 |

所有落盘路径在写入前都会逐级检查路径与软链接，拒绝 `..` 或软链接指向输出目录之外。

### 4.2 `manifest.json` 的路径处理

`download` 与 `cloud download` 会在输出目录下维护 `manifest.json`（使用目录文件锁保证并发安全；如遇损坏文件会自动备份为 `manifest.json.corrupt.<ts>`）。落盘到输出目录内的文件一律保存相对路径，整体移动或拷贝数据文件夹后，可以直接对新目录运行 `cmipget verify`。复用 `--local-root` 的文件会在清单中标明 `source="local_pool"`，并在 `verify` 时核对 `--local-root` 权限。

### 4.3 `source` 字段取值

| `source` | 含义 | 是否有 SHA-256 |
|---|---|---|
| `stac` | ESGF-NG STAC 索引资产，或通过 checksum/`tracking_id` 验证的 Solr 副本 | 有（极少数未发布校验和的文件除外） |
| `local_pool` | 复用 `--local-root` 中的本地文件 | 同原资产 |
| `catalog_probe` | `--probe-missing` 从 THREDDS `catalog.xml` 扫到的未入库文件 | 无（`null`） |
| `guessed` | `--probe-missing` 根据相邻文件名年份格式推算并确认存在的缺口文件 | 无（`null`） |
| `cloud_zarr_gcs` / `cloud_zarr_aws` | 从 Pangeo GCS / AWS Zarr 切片转存的 NetCDF4 | 无 |

## 5. 镜像、共享本地池、代理与多段下载

### 5.1 镜像配置（`--mirror`、`CMIPGET_MIRRORS`、`mirrors.toml`）

支持两种规则，并可在规则前加 `prefer:`（优先走镜像，默认）或 `fallback:`（源站失败后再走镜像）：

- 前缀替换：`https://src-host/thredds/fileServer=>https://mirror.example.edu/cmip`
- 基址拼接（按资产 `local_path` 拼接）：`fallback:http://10.10.0.5/esgf-mirror/`

```bash
cmipget download ... --mirror "prefer:https://esgf-data1.llnl.gov=>https://mirror.myuni.edu"
export CMIPGET_MIRRORS="fallback:http://10.10.0.5/esgf-mirror/"
```

全局配置文件默认位置为 `${XDG_CONFIG_HOME:-~/.config}/cmipget/mirrors.toml`：

```toml
[[mirrors]]
match_prefix = "https://esgf-data1.llnl.gov/thredds/fileServer"
replace_prefix = "https://mirror.myuni.edu/esgf"
priority = "prefer"

[[mirrors]]
base_url = "http://10.10.0.5/cmip-mirror"
priority = "fallback"
```

用户自己配置的镜像允许使用局域网或内网 IP；来自远端 STAC、Solr、THREDDS 或云目录的发现 URL 会经过 SSRF 检查，阻止私网、回环和云元数据地址，只允许同源重定向。

### 5.2 共享只读本地池（`--local-root` / `CMIPGET_LOCAL_ROOTS`）

```bash
cmipget download -o ./exp_a -p cmip7 -e historical -v tas -f mon --local-root /public/CMIP7 --local-root /scratch/cmip_cache
export CMIPGET_LOCAL_ROOTS="/public/CMIP7:/scratch/cmip_cache"   # Windows 用分号 ; 分隔
```

`cmipget` 不会修改只读池中的文件，仅在文件名及文件大小/校验和匹配时跳过重下。

### 5.3 节点测速记录（`host_stats.json`）

程序会在 `${CMIPGET_CACHE_DIR:-~/.cache/cmipget}/host_stats.json` 记录各个 ESGF 文件服务器的成功次数、连续失败次数和 EWMA 速度，下次规划下载链接顺序时自动把更稳定快速的镜像排到前面。

### 5.4 代理与后台密码隔离

```bash
cmipget search -p cmip7 -v tas --proxy http://127.0.0.1:7890
```

代理支持 `http://`、`https://`、`socks5://`、`socks5h://`。如果 `--background` 启动后台任务时传入的代理带有用户名密码，`cmipget` 会把凭据从写入磁盘的 `config.json` 中剥离，只通过环境变量 `CMIPGET_WORKER_PROXY` 传给后台子进程。

### 5.5 多段 Range 下载说明

部分 ESGF 服务器支持 `206 Partial Content` 分段下载，但不会在响应头中提前返回 `Accept-Ranges: bytes`。开启 `--segmented` 后，对达到 `--segment-min-mb`（默认 32 MB）的文件会先试探 `Range: bytes=0-0`；确认返回 `206` 且文件长度匹配后，再开 `--segments`（默认 4）个并发连接分别拉取各字节区间。若服务器拒绝分段或分片失败，会回退到单连接断点续传。

对于新建的分段任务，如果文件达到 32 MiB 且启用了 SHA-256 校验，各连接会分别写入同一份 `.part.ranges` 文件的不同区间。文件显示的大小包含尚未下载的部分。续传时请保留旁边的 `.part.ranges.map` 进度文件。更改并发数后仍会沿用原来的分段边界。若进度表损坏或与文件不匹配，请先将两者一起移到其他位置，再重新下载。整份文件校验通过后才会交付。已有的 `.seg` 分片仍会按原方式合并。

启用校验且数据源提供 SHA-256 时，单连接下载会重新读取已保存的文件，核验通过后再交付。若要独立复查磁盘上的文件，请运行 `cmipget verify OUTPUT --json`。

## 6. Python SDK

`CMIPClient` 提供异步接口，也附带同步包装方法 `*_sync`。

### 6.1 同步调用

```python
from cmipget import CMIPClient, DownloadConfig, Query

client = CMIPClient(
    node="auto",
    local_roots=["/public/cmip_pool"],
    mirrors=["fallback:http://10.10.0.5/cmip-mirror/"],
)

terms = client.resolve_terms_sync(["地表气温", "高排放"], project="cmip7")
facets = client.facets_sync(project="cmip7", fields=["source_id", "experiment_id"])

query = Query(
    project="cmip7",
    source_id=["ACCESS-ESM1-6"],
    experiment_id=["historical"],
    variable_id=["tas"],
    frequency=["mon"],
    years="2000-2014",
    one_member=True,
)
plan = client.plan_sync(query, output_dir="./cmip_data", layout="compact", max_total_gb=10.0)
print(f"Files: {plan.files_to_download}, Bytes: {plan.bytes_to_download}")

report = client.download_sync(
    plan,
    config=DownloadConfig(concurrency=4, segmented=True, segment_count=4, verify_checksum=True),
)
verify_res = client.verify("./cmip_data")
audit_res = client.audit_sync("./cmip_data")
client.export(plan, fmt="aria2c", output_path="./cmip_data/files.aria2")
```

### 6.2 异步、进度回调与 `PostProcessor` 钩子

```python
import asyncio
from pathlib import Path
from cmipget import CMIPClient, DownloadConfig, PlannedFile, Query


class PrintHook:
    async def process(self, file_path: Path, item: PlannedFile) -> Path:
        print(f"Verified: {file_path.name} ({file_path.stat().st_size} B)")
        return file_path


def on_progress(completed, files, done_bytes, total_bytes, filename):
    if total_bytes:
        print(f"  {filename}: {done_bytes * 100 / total_bytes:.1f}%")


async def main() -> None:
    async with CMIPClient(timeout=30.0) as client:
        q = Query(
            project="cmip6",
            experiment_id=["historical"],
            variable_id=["tos"],
            table_id=["Omon"],
            one_member=True,
        )
        plan = await client.plan(q, output_dir="./cmip6_tos")
        report = await client.download(
            plan,
            config=DownloadConfig(segmented=True, segment_count=4),
            post_processor=PrintHook(),
            on_progress=on_progress,
        )
        print("Downloaded:", report.downloaded)


asyncio.run(main())
```

### 6.3 后台任务与云端镜像导出

```python
job = client.start_job(plan, config=DownloadConfig(segmented=True))
status = client.get_job(job.job_id)
all_jobs = client.list_jobs()

cloud_res = client.search_cloud_sync(
    Query(
        project="cmip6",
        source_id=["CanESM5"],
        experiment_id=["historical"],
        variable_id=["tos"],
        table_id=["Omon"],
    ),
    provider="gcs",
)
if cloud_res.stores:
    out_meta = client.download_cloud_store_sync(
        cloud_res.stores[0], output_dir="./cloud_out", years="2000-2014"
    )
    print(out_meta["dest_path"])
```

## 7. 环境变量与配置文件

| 名称 | 默认路径 / 默认值 | 说明 |
|---|---|---|
| `CMIPGET_CACHE_DIR` | `~/.cache/cmipget` | 存放节点速度统计 `host_stats.json` 和 Pangeo 云目录 CSV 缓存 |
| `CMIPGET_MIRRORS` | 未设置 | 逗号或换行分隔的镜像规则，优先级低于 `--mirror` 和显式配置文件路径 |
| `${XDG_CONFIG_HOME:-~/.config}/cmipget/mirrors.toml` | `~/.config/cmipget/mirrors.toml` | 全局默认镜像规则文件（`[[mirrors]]`） |
| `CMIPGET_LOCAL_ROOTS` | 未设置 | 只读共享本地 CMIP 目录列表（POSIX 用 `:` 分隔，Windows 用 `;` 分隔） |
| `CMIPGET_JOBS_DIR` | `~/.cmipget/jobs` | 后台作业的状态文件、日志、文件锁与计划文件存放目录 |
| `CMIPGET_ALLOWED_ROOTS` | 未设置 | 可选的 MCP 工具目录白名单（POSIX 用 `:` 分隔，Windows 用 `;` 分隔），限制可访问的读写路径 |
| `CMIPGET_ALLOW_FAKE_IP` | 未设置 | 设为 `1` 允许 TUN fake-IP 透明代理返回的 RFC 2544（`198.18.0.0/15`）DNS 解析地址（或直接传 `--proxy`） |
| `CMIPGET_WORKER_PROXY` | 内部使用 | 用于把包含账号密码的代理 URL 从主进程安全传给后台子进程 |

## 8. 常见问题

1. 搜索返回 0 条结果怎么办？
   检查是否在默认的 `-p cmip7` 下传了 CMIP6 专用参数（如 `-t Amon` 或 `-e ssp245`）。可以先运行 `cmipget check` 确认参数，或用 `cmipget facets -p cmip7` 看目前线上有哪些模式。如果加了 `-yr`，也可能是该试验在指定年份外没有文件。

2. 遇到 `10 GB` 拦截提示（`confirmation_required`）怎么处理？
   这是默认的体积保护上限，防止误下几百 GB 数据。核对大小无误后，CLI 加上 `--yes` 或调大 `--max-gb`（MCP 传 `confirm_large=True` 或增大 `max_total_gb`）即可继续。

3. 单个 ESGF 节点下载特别慢或卡住怎么办？
   单连接速度连续 30 秒低于 20 KB/s 时会自动断开并更新 `host_stats.json`，随后切换到下一个副本或节点（CMIP6 默认还会从 Solr 检索校验一致的副本）。对于超过 32 MB 的文件可以加 `--segmented`，或者用 `--node east` 换备用发现节点。

4. 运行 `verify` 时提示共享池文件越界怎么办？
   `manifest.json` 里指向输出目录之外的 `local_pool` 记录需要再次显式授权路径。在运行 `cmipget verify` 时加上相同的 `--local-root` 参数，或提前配置 `CMIPGET_LOCAL_ROOTS` 即可。

5. 为什么 `--probe-missing` 下来的文件没有 `sha256`，而且 `audit` 显示 `unindexed`？
   因为这些文件在 ESGF-NG STAC 索引中尚未登记，是由 THREDDS `catalog.xml` 或年份规律探测到的，线上没有官方校验和。等节点后续完成 STAC 入库后再跑 `cmipget audit` 就能检查更新。

6. 运行 `cmipget cloud download` 报错缺依赖怎么处理？
   安装云端扩展 `pip install "cmipget[cloud]"`。如果本地需代理访问 Google Cloud / AWS，请一并传入 `--proxy`。


## 任务恢复与本地验收

在源码目录运行 `pip install -e '.[science]'` 安装开发版和可选的 NetCDF 依赖。每个独立任务使用自己的输出目录。普通下载和修复都在当前用户的 `CMIPGET_JOBS_DIR` 下记录队列，默认路径为 `~/.cmipget/jobs/.transfers/<目录摘要>/`。其中 `queue.sqlite` 含候选下载地址，可能带有签名，请勿公开。事件日志为 `events.jsonl`。使用相同账号、任务目录和输出路径恢复。单独复制 manifest 无法恢复队列。

CLI 后台下载和 MCP 的 `start_download_job` 默认启用分段和五轮延迟重试。前台和 SDK 默认不额外重试整份文件。用 `--recovery-rounds` 或 `DownloadConfig(recovery_rounds=5)` 调整。每轮等待 1、5、25、125、360 分钟，服务器的 Retry-After 可以延长等待。等待时释放文件并发名额。用 `--no-segmented` 禁用分段。每个分段工作线程按需领取约 64 MiB 或更小的区块，保留已有分片边界。相同节点的并发上限从 4 起步，成功后增加，遇到网络故障减半，最高为 16。该上限在单次下载内共享。

```bash
cmipget dashboard ./cmip_data --json
cmipget dashboard ./cmip_data --html progress.html
cmipget dashboard ./cmip_data --port 8765
cmipget repair ./cmip_data --dry-run --json
cmipget repair ./cmip_data --background --json
cmipget verify ./cmip_data --level scientific --json
cmipget audit ./cmip_data --scientific --html audit.html
```

监控页仅监听 127.0.0.1，每三秒刷新。导出报告时请指定新文件。网络速率按最近 5 分钟、1 小时和 24 小时的完整窗口计算，计入写入分片的数据，排除协议开销。完成速率只计本轮完成文件的新增字节。复用和重复字节根据文件大小与本次接收量估算，两者同时存在时会低估。

进程退出后，用 `repair --dry-run` 按文件大小估算补下载量。看到 `CHECKSUMS_DEFERRED` 时，实际下载量可能增加。后台任务会在传输前检查可用哈希，重新核对磁盘空间和下载上限。如果任务报告 `confirmation_required`，请按新的下载量重新确认。

分片和断点续传需要已知 SHA-256，并开启校验。否则每次重试都从头下载。处理过的文件按最终产物的哈希检查，损坏时需用原处理流程手动恢复。外部校验待完成时，用 `repair --validate-cmd` 重新指定可信命令，或通过 Python 传入校验函数。内置 NetCDF 检查无法代替这一步。只读本地池文件不参与修复。确认磁盘空间、候选文件及容量后再启动修复。超出 10 GiB 或有未知大小时需要确认后加 `--yes`。修复不会执行保存的外部命令。机器重启后需重新启动修复进程。

只有 SHA-256 匹配的文件计入 `ok`。`no_checksum` 表示缺少校验值，`size_ok` 表示仅核对了大小，`failed` 表示检查失败。可读性待检查数 `checks_pending` 单独统计，可能包含 SHA-256 已通过的文件。原地复用文件且没有匹配的历史记录时，来源标为 `local_reuse`，下载主机和获取时间留空。

修复使用共享文件的任务前，请用 `CMIPGET_LOCAL_ROOTS` 指定允许访问的目录。共享文件丢失或发生变化时需要重新生成计划。即使使用不同任务库，同一输出目录也只允许一个下载任务写入。

`verify --level` 可选 `size`、`checksum`（默认）、`readable` 和 `scientific`。缺依赖或检查超时会保留文件，查看 `CHECK_PENDING`。科学审计按 manifest 中已有的模式与试验检查覆盖关系，抽读变量首尾、识别 CF 坐标、检查日/月/年时间轴和 `historical` 到 `ssp*` 或 `scen7-*`、`esm-hist` 到 `esm-scen7-*` 的衔接。不同成员或网格会提示复核。没有声明时间频率时不推断缺口。未列入清单的目标模式或起止年份需要另行对照计划。普通 `audit` 仍查询线上撤回与替代版本。

## 批量需求与对账

保存 UTF-8 编码的 `needs.csv`。每行一个组合，必填列为 `model,experiment,variable,frequency`。可选列为 `project,member,grid,years`。省略项目时采用命令行的项目，默认 CMIP7。年份按文件时间范围重叠筛选。

```csv
project,model,experiment,variable,frequency,member,grid,years
cmip6,CanESM5,historical,sos,day,r1i1p1f1,gn,2011-2014
cmip6,CanESM5,ssp245,sos,day,r1i1p1f1,gn,2015-2020
```

```bash
cmipget plan --requirements needs.csv -o data --json > plan.json
cmipget export --requirements needs.csv -o data --format idm --out-file links.txt --batch-size 100 --json
cmipget download --requirements needs.csv -o data --background --json
cmipget reconcile data samples --plan plan.json --scientific --json
```

先检查计划，外部导出与内置下载任选一种。下载和导出都会重新查询。最后一条适用于两个目录分别保存主批和样本的情况，可重复传入 `--plan`。对账按清单相对路径定位，要求计划文件名唯一且有 SHA-256。只检查清单所列文件，不扫描目录中未登记的文件。

`coverage` 逐行列出实际成员、网格、文件数和已知字节数。重叠行会各自统计，总量以去重后的计划为准。零命中复查一次，CMIP6 会联合 Solr。出现 `zero`、`error` 或 `ambiguous` 时，先核对筛选条件、服务状态和成员。CSV 下载及导出会暂停，容量确认不能跳过此检查。`discovery_health` 是本次检索的请求统计，`download_health` 来自历史传输，unknown 表示无记录。

`--format csv` 导出 URL、校验和、大小和路径。IDM 使用文本网址导入，每批最多 100 行，另存同名 CSV 供校验。分批文件带序号，已有同名文件时拒绝覆盖。

后台任务的 `runtime` 记录实际解释器和版本，`authorization` 记录启动时的计划摘要与范围，`handoff` 提供状态、核验和修复预览命令。`session_bytes` 只计本次 worker 收到的有效载荷，包含重试流量。`session_bps` 是从本次启动起的平均字节速率。`bytes_downloaded` 包括复用进度。磁盘写入卡死或进程退出后仍需检查任务状态并使用 repair。

## 冻结计划和下载中心

运行 `cmipget dashboard ./cmip_data`，用终端打印的完整链接进入本地工作区。指定目录时，只能查看该目录的任务，新计划也写入这里。不指定目录时，新计划默认使用 `./cmip_data`，并可查看当前任务库中的其他目录。链接含控制密钥，请勿分享。

1. 在「新建下载」输入模式、试验、变量和年份。检索生成计划，不会启动下载。网页采用默认的 50 个数据集上限，大范围查询请细分条件。
2. 在「核对清单」检查文件、成员、网格和磁盘空间。先解决歧义。超过 10 GiB 或大小未知时，需额外勾选确认。点击「批准此计划」，再点击「启动后台下载」。同一标签页刷新可恢复最近计划，服务重启后需重新检索。
3. 进入「进行中 → 详情」查看任务进度。文件清单和速度曲线覆盖整个目录。「高级详情」提供镜像、分段、事件、优先级和快照导出。在「异常与取消」重试失败或已取消的任务。
4. 在「已完成 → 本地校验」选择目录执行 SHA-256 校验或联网版本检查。通过同页的「科学审计」和「科研报告」检查数据并导出 HTML。
4. 「系统设置」可检查节点和磁盘。保存的并发、分段、恢复轮数和防休眠设置也适用于以后未指定配置的 `cmipget run`。

```bash
cmipget plan create --requirements needs.csv -o data --json
cmipget plan inspect ID --json
cmipget doctor --plan-id ID --json
cmipget plan approve ID --json
cmipget run ID --json
cmipget dashboard
cmipget report data --plan-id ID --format html -o acquisition.html
```

将 ID 替换为第一步返回的 64 位计划摘要。核对成员、字节数、磁盘、警告和镜像后再批准。超过容量上限或未知大小时，确认后在 approve 命令上加 `--yes`。run 仅使用清单内的候选地址，再次校验计划和磁盘。链接过期时需创建新计划。原来的 plan 和 download 命令仍会分别检索。

- doctor 分开检查 STAC、Solr 和每个下载主机的一项 Range 样本。使用 `--offline` 跳过网络。单个节点失败或返回重定向时会提示 review。计划中 routes 显示历史表现和候选排序，实际尝试记录在 ROUTE 事件中。
- dashboard 默认列出当前任务库的全部任务，指定目录时只显示该目录。打开终端打印的完整链接，链接包含临时控制密钥，切勿公开。服务仅监听本机。远程使用可通过 `ssh -L 8765:127.0.0.1:8765 Group` 转发。页面断线后自动重连，显示最近 1000 条回放事件。文件和速度按目录汇总。
- `cmipget jobs pause JOB` 请求暂停，等待状态变为 paused 后用 `jobs resume JOB` 继续。暂停需要后台进程存活。进程退出后，使用 `jobs retry JOB` 从失败或取消的任务创建新任务，或先执行 repair 预览。外部校验命令和代理需要重新提供。无可靠校验和的文件无法安全复用部分内容。
- `cmipget jobs priority JOB high` 调整文件调度，支持 low、normal、high。高优先级任务运行期间，低优先级任务等待领取新文件，已在传输的文件不抢占。后台进程尝试阻止系统休眠，环境变量 `CMIPGET_KEEP_AWAKE=0` 可关闭。操作系统拒绝时下载继续。
- `cmipget config export settings.json` 导出 run 使用的传输设置，修改后用 `cmipget config import settings.json` 导入。单次覆盖使用 `run ID --config settings.json`。不导入代理凭据、外部命令或关闭校验的选项。
- 内容校验失败的临时文件和原因保留在输出目录的 `.cmipget/quarantine/`。隔离文件占用磁盘空间，请核对证据后自行管理。报告支持 markdown、html 和 `--json`，会重读文件。数据集 PID、版本、原记录时间和校验和仅在有依据时提供。重放命令依赖同一任务库中的已审批计划。

## 后台任务与科研报告

`cmipget download` 增加 `--rate-limit-kib`。例如 `--rate-limit-kib 8192` 将同一任务内的文件和分段合计限制在约 8 MiB/s。0 表示不限速。多个任务分别限速。下载中心可以批量暂停、继续，或把设置页保存的并发数和限速应用到正在运行及排队的任务。应用时会重新打开传输并复核已有文件，不能续传的服务器可能重新传输部分数据。

后台任务在可用空间降至 100 MiB 时等待，空间恢复后继续。合并前还需要留出完整文件的空间，合并中空间不足时保留分段。重启任务或调整限速、并发后仍会遵守服务器指定的 Retry-After 等待期限。异常退出的子进程最多重启三次，重启前分别等待 1、2、4 秒。取消、已报告失败、守护进程退出或系统重启不触发该机制。网络重试受 `--recovery-rounds` 限制。查看 `jobs status` 的 `restarts`、`waiting_for` 和 `runtime`，结合 `diagnose` 的 `streams` 与 `errors` 定位问题。

```bash
cmipget report ./cmip_data --plan-id PLAN_ID --format html -o coverage.html
cmipget report ./cmip_data --plan-id PLAN_ID --format json -o coverage.json
cmipget report ./cmip_data --format csv -o files.csv
```

使用同一输出目录的冻结计划。HTML 和 JSON 按模式、试验、变量、成员与网格列出应有、校验通过及缺失文件数。CSV 每个文件一行。`dataset_references` 汇总目录中的数据集标识、版本和可用 PID。用于论文前请核对数据中心提供的作者、引用要求和 DOI。

网页报告默认统计整个目录。选择已批准的计划后，可按该计划的文件和试验核对覆盖情况。

### 下载与任务控制

- 导出 wget 脚本时，有 SHA-256 的文件支持断点续传。校验失败会从头重试一次。没有 SHA-256 时，脚本另建临时文件完整下载，保留原有断点。若数据源提供大小，脚本会核对字节数。大小一致不能证明内容一致。
- 使用 `--probe-missing` 时，超过 2 MiB 的 THREDDS 目录会在 `notices` 中提示，未被索引的文件可能未全部发现。
- `jobs pause/resume/retry/priority/cancel` 支持 `--plan-sha256`。传入上次查看 `jobs status JOB --json` 时的 `authorization.plan_sha256`，任务计划不一致时会拒绝操作。未指定时 CLI 读取当前摘要，旧版无摘要任务仍可直接控制。
- `doctor` 和 `reconcile` 默认显示可读结果，脚本请使用 `--json`。MCP 配置默认输出缩进 JSON，加 `--json` 输出单行 JSON。

CMIP6 导出示例为 `cmipget export -p cmip6 -v tas --solr-search --format urls`。MCP 的 `export_download_list` 接受 `solr_search=true`。

## 目录接管、年份覆盖和完成回调

请在下载完成后执行 `cmipget adopt DIR --checksums`。若文件大小或摘要与原清单冲突，接管会中止并保留原清单。不同目录的同名文件按相对路径分别记录。URL 匹配多个同名文件时，请缩小接管目录。新接管记录以 `checksum_origin` 区分本地计算的摘要 `local` 和 URL 清单提供的摘要 `url_list`。本地摘要可用于后续比对，无法单独证明最初下载正确。

CSV 行指定 `years` 时，检查已覆盖年数 `covered_years`、请求年数 `requested_years`、覆盖率 `year_coverage`（0–1）、未确认覆盖的年份区间 `missing_year_ranges`（含首尾）及年份未知的文件数 `unknown_year_files`。重叠年份只计一次。已知缺年标记为 `partial`，覆盖情况无法确定时标记为 `unknown`。两者均阻止审批、导出和下载。缺月、缺日仍需检查 NetCDF 时间轴。

冻结计划在提交和后台进程启动时重新检查空间，计划 ID 不变。Python 的 `on_file_complete` 可能在清单落盘后分批通知。实时进度请使用 `on_progress`。
