# cmipget 中文使用手册

其他文档：[项目首页](../README_zh.md) · [AI 提示词模板](prompts.md) · [AI Agent 与 MCP 指南](agent-guide_zh.md) · [English User Guide](user-guide.md)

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

`cmipget` 是纯 Python 包（`py3-none-any`，需要 Python 3.10 及以上版本），不依赖 Rust 或 C 编译器。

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

`cmipget` 直接对接 ESGF-NG STAC 接口，默认查 `cmip7`，也支持 `-p cmip6` 和跨代检索 `-p all`。常用对照词条另外整理在 [cmip7-vs-cmip6.md](../skills/cmipget-agent/references/cmip7-vs-cmip6.md)。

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
- `--segmented / --no-segmented`：大文件多段 HTTP `Range` 并发开关（默认关闭）。
- `--segments`：单文件分段连接数（默认 `4`，范围 `2..16`）。
- `--segment-min-mb`：触发分段的最小文件大小（默认 `32` MB）。
- `--solr-fallback / --no-solr-fallback`：CMIP6 主链接下载失败时，是否从传统 ESGF Solr 查找具有相同 SHA-256 或 `tracking_id` 的副本（默认开启）。
- `--max-gb` 与 `--yes`：待下载体积大于 `--max-gb`（默认 `10.0` GB）且没传 `--yes` 时不会开始传输，`--json` 下返回 `status="confirmation_required"`。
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

### 3.8 `cmipget export`：导出外部下载列表

```bash
cmipget export --format aria2c --out-file cmip.aria2 -p cmip7 -e historical -v tas -f mon --one-member
cmipget export --format wget --out-file download.sh -p cmip7 -e historical -v tas -f mon
```

支持 `urls`、`aria2c`、`wget`（生成带 `.part` 原子重命名和可移植 SHA-256 校验的 shell 脚本）、`globus`、`opendap`、`kerchunk` 六种格式。

### 3.9 `cmipget cloud`：第三方 Pangeo GCS / AWS 云端 Zarr

```bash
cmipget cloud search -v tos -e historical -t Omon --one-member --provider all
cmipget cloud download -v tos -e historical -t Omon -m CanESM5 -yr 2000-2014 --provider gcs --max-stores 1 -o ./cmip_data
```

Pangeo 云端镜像只包含 CMIP6 数据，属于第三方转制的 Zarr，内容与 ESGF 原始 NetCDF 不保证逐字节一致，也没有 ESGF SHA-256（在 `manifest.json` 中标记为 `cloud_zarr_gcs` 或 `cloud_zarr_aws`）。`cloud download` 默认限制每次最多导出 `--max-stores 5`，超出需传 `--yes` 或调高上限。索引文件会缓存在本地缓存目录，加 `--refresh` 可强制刷新。

### 3.10 `cmipget mcp` 与 `cmipget skill`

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


def on_progress(filename: str, done_bytes: int, total_bytes: int | None) -> None:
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
