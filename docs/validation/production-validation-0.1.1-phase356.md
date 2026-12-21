# Phase 3/5/6 自主下载验收：CMIP6 逐日海表盐度 `sos` 与已有 `tos` 配对

**方案 A 已完成下载。原自动对账只认出 89/91 个文件，未通过无人值守验收。**
私有运行目录：`<PRIVATE_RUN_DIR>`
样本证据生成于 2026-12-16 12:54 UTC。主批恢复记录见 3.4。

### 2026-12-19 复核

五份清单共 91 个文件，87,496,433,017 字节。原始计划哈希、文件名集合、磁盘大小和清单 SHA-256 均匹配。主批 89 个文件沿用原对账的内容校验结果，两个样本本次重新计算 SHA-256 均通过。用临时清单按模式重跑科学审计，三组均为 `ok`，未发现时间缺口。CanESM5 共 84 个文件，覆盖 historical、ssp126、ssp245、ssp585。MRI-ESM2-0 的 3 个和 UKESM1-0-LL 的 4 个文件仅覆盖 historical，符合方案 A。原始清单和数据未改动。

- 原编排器于北京时间 12 月 18 日 00:22 返回 `completed_with_reconciliation_failures`。恢复后运行约 27.4 小时，期间 CanESM5 停滞，人工重启 worker 并调整计划。该次运行不能计为连续 72 小时无人值守通过。
- 私有脚本 `orchestrate_main_resume.py` 中的 `file_valid` 和 `reconcile_91` 均直接拼接样本根目录和文件名，漏掉了清单中的 `cmip6/<experiment>/sos/CanESM5/`。这导致样本重复下载后仍被判缺失。仅审计主批也会漏掉 historical 2011–2014 和 ssp245 2015–2020。
- 复核时两套 CLI 包装器均优先加载私有 `repo/src`。下载环境按该路径导入得到 0.1.1，且 jobs.py、downloader.py、cli.py 与本地工作区逐字节一致。另一个目录中的 0.1.0 不能证明本次运行使用旧版。人工重启进程的实际导入路径未留证。
- 后续验收应从各清单相对路径定位文件，按冻结计划核对后合并审计。记录每次 worker 启动时的版本和模块路径。重启回归测试应覆盖已完成文件零重复请求、同大小坏文件重新下载、停滞后自动恢复。

## 1. 范围、隔离与只读约束

- 目标：为 `<ARCHIVE_DIR>/` 中已有 CMIP6 日海温 `tos` 寻找可配对的逐日海表盐度 `sos`（`CMIP6`、`Oday`、`sos`），优先相同模式、成员、网格和时期，并用于海洋极端事件研究。
- 未配置可用的 cmipget MCP 工具，本轮使用最新工作区 `cmipget 0.1.1` 的 CLI `--json` 路径；代码来自本地工作区副本复制到私有目录，未修改仓库代码。
- 私有目录隔离了 `repo/`、`bin/`、`cache/`、`jobs/`、`data/`、`logs/`、`plans/`、`state/`、`scripts/`、`tmp/`、`home/`，权限为私有。缓存、job 目录、HOME、TMPDIR、XDG 缓存均指向该运行目录。
- 生产目录 `<ARCHIVE_DIR>/`、`/data/incoming/CMIP6/`、`/data/incoming/CMIP6_Renj/` 严格只读：仅只读读取 `<ARCHIVE_DIR>/manifests/file_manifest.json` 作为已有 `tos` 目录基线；未写入、移动、删除、覆盖任何生产文件，未停止其他用户/上一轮生产进程。
- 生产基线 4 个文件在任务开始与结束时 SHA-256 均一致：
  - `manifests/file_manifest.json`: `e8ff5161929fb210be11ad227c83b7f0a29b161a4d6db5c1dd8c3f158e682280`
  - `state/download_state.json`: `a664ec1e882bb9f46cb5e5eca64d4d7fc08c5420cfabf5f7fd4fff254781eebb`
  - `README.md`: `f1edf346b36d033dec54d2e3be16ab177cda251ad2b4bea814e2e100bba3253f`
  - `scripts/run_cmipget.py`: `4046c02f6d05d1c28697a1c94c23005ea4655f7a98785810ec27ba57e9ddfad0`
- 已有生产 `tos`：2031 个 `.nc` 文件，26 个模式，约 1838.116 GB（十进制），全部 `Oday`；全量只读查找未发现本地已有 `sos_*.nc`，因此不存在小样本待下载文件与生产 `sos` 重复的问题。

## 2. 候选发现与可配对范围

- 发现通道：ESGF-NG STAC 与 CMIP6 Solr 均检索 `project=cmip6, variable_id=sos, frequency=day, table_id=Oday, experiment_id=historical,ssp126,ssp245,ssp585`，两者一致返回 **168 个数据集 / 1413 个文件 / 1,747,980,299,704 B（约 1747.98 GB）**，覆盖 6 个模式：CanESM5、MRI-ESM2-0、UKESM1-0-LL、CESM2、CESM2-FV2、CESM2-WACCM-FV2。
- 与已有 `tos` 清单按 **模式 + 成员 `variant_label` + 网格 + 试验** 严格交集，只有 3 组能直接同成员同网格配对；其余 105 个 sos 成员/网格组在已有 `tos` 中没有同名同成员同网格记录（部分模式如 CESM2-WACCM 的已有 `tos` 与仅有 `sos` 的 CESM2-WACCM-FV2 模式名也不同）。
- 严格可配对的全集（3 组）：**91 个文件，87,496,433,017 B = 87.496433 GB（十进制）**。这是当前索引中所有能严格配对的 `sos`，低于用户期望的 100–200 GB 下限，因此不通过换变量或混入不配对文件来凑数。
- 其他候选情况：
  - CanESM5 `r1i1p1f1` `gn`：与已有 `tos` 的 4 个试验完全对应，共 84 文件，63,782,538,470 B（63.782538 GB）；日期范围：historical 1850-01-01 至 2014-12-31（17 文件，12.616105 GB），ssp126 2015-01-01 至 2300-12-31（29 文件，21.967837 GB），ssp245 2015-01-01 至 2100-12-31（9 文件，6.613170 GB），ssp585 2015-01-01 至 2300-12-31（29 文件，22.585426 GB）。
  - MRI-ESM2-0 `r1i1p1f1` `gn`：只索引到 historical `sos`，3 文件，13,724,766,164 B（13.724766 GB），1850-01-01 至 2014-12-31；已有 `tos` 有 historical/ssp126/ssp245/ssp585，但索引未找到可配对的 MRI `sos` 情景文件。
  - UKESM1-0-LL `r1i1p1f2` `gn`：只索引到 historical `sos`，4 文件，9,989,128,383 B（9.989128 GB），1850-01-01 至 2014-12-30；已有 `tos` 有四个试验，但索引未找到可配对的 UKESM `sos` 情景文件。
  - 其余 23 个已有 `tos` 模式在本次 STAC+Solr 索引中没有可配对的 `Oday sos` 记录；未擅自改用其他变量或其他表。其他成员/网格（例如 MRI `gr`、CanESM5 第二成员 `r2i1p1f1` 等）没有对应成员/网格的已有 `tos`，列为可选扩展而非严格配对核心。
- 索引完整性与告警：CLI 对 168 个数据集给出 `variant_label` 与 `grid_label` 多样性提醒（53 个成员标签，2 个网格标签 `gn`/`gr`），无其它 notice/hint；样本及主批计划均显式锁定模式、成员、网格、试验，未依赖 `--one-member` 自动抽样。

## 3. 小样本真实下载与 Phase 3/5/6 实测

### 3.1 样本选择与安全字段

选择连续研究时段 **2011-01-01 至 2020-12-31** 的 CanESM5 `r1i1p1f1` `gn` `sos` 两个独立文件，分别用于单流与分片对比；同模式/成员/网格且与已有 `tos` 时期连续相接，适合后续极端事件分析：

| 用途 | 文件 | 试验/日期 | 大小（B） | SHA-256 | 计划状态 |
|---|---|---|---:|---|---|
| 单流 | `sos_Oday_CanESM5_historical_r1i1p1f1_gn_20110101-20141231.nc` | historical / 2011-01-01..2014-12-31 | 307,666,387 | `0d3e2cf075381d754ba40fc1248ff01326d8e384df90d81c7d4adf171cbc7e7b` | 1 文件，1 个 ORNL URL |
| 分片 | `sos_Oday_CanESM5_ssp245_r1i1p1f1_gn_20150101-20201231.nc` | ssp245 / 2015-01-01..2020-12-31 | 460,623,854 | `b8aca1463db2692caba7e256236b4ba45db3a11912d9979e9a8861c40115aaa0` | 1 文件，1 个 ORNL URL |

- 两次 `plan --json` 均检查：`total_files=1`、`files_to_download=1`、`files_skipped=0`、`files_reused_local=0`、`warnings=[]`、`hints=[]`、`notices=[]`、`disk_ok=true`、`exceeds_limit=false`、`max_total_gb=10.0`，磁盘可用约 20.09 TB（十进制），SHA-256 与大小均已给出，URL 单一无歧义；未使用 `--yes`。
- 合并样本计划：2 文件，768,290,241 B = 0.768290241 GB（十进制），远低于未确认预算上限 10 GB（十进制）；未拆分规避限额。
样本依次执行单流下载、校验、分片基准、分片下载及审计。主批与首次测试同时运行，另在无主批流量时重测基准。

### 3.2 真实下载结果、重试/复用、资源与验证

两个 job 均完成（`status=completed`，`failed=0`，`skipped=0`，`sha256_verified=true`）：

| 指标 | 单流样本（`cd151ac70e18`） | 分片样本（`b13f497cf31d`） |
|---|---|---|
| 下载参数 | `--background --no-segmented --concurrency 1 --max-gb 10 --verify` | `--background --segmented --segments 8 --segment-min-mb 32 --concurrency 1 --max-gb 10 --verify` |
| 开始（UTC） | 2026-12-16T11:47:51.626Z | 2026-12-16T12:30:28.663Z |
| 完成（UTC） | 2026-12-16T12:25:30.751Z | 2026-12-16T12:47:09.709Z |
| 实际耗时 | 2259.125 s（37m39.12s） | 1001.045 s（16m41.05s） |
| 完成字节 | 307,666,387 B | 460,623,854 B |
| 实际端到端吞吐（含建连/等待，受干扰） | 136,188 B/s = **0.1362 MB/s**（0.1299 MiB/s） | 460,143 B/s = **0.4601 MB/s**（0.4388 MiB/s） |
| 文件结果 | 1 downloaded，SHA-256 与计划一致 | 1 downloaded，SHA-256 与计划一致 |
| 复用/浪费/错误 | `reused_bytes=0`, `wasted_bytes=0`, `error_type=null` | `reused_bytes=0`, `wasted_bytes=0`, `error_type=null` |
| 重试 | job report 未见错误/重试记录；`worker.log` 为空，worker 未暴露独立重试计数 | 同左；分片使用 8 个 Range 段，修复/重试未在 report 中记录 |
| 残留文件 | sample_single 无 `.part/.seg/.tmp` | sample_segmented 无 `.part/.seg/.tmp` |

- 连接/复用：单流为 1 个文件连接；分片在 `concurrency=1` 下以 8 个并发 Range 段下载（文件级并发 1 × 段数 8，连接池上限 `1*8+4=12`），后台恢复轮次默认 5；两个样本均为全新空目录，本地复用为 0，无跨 job 复用。
- 节点表现：本轮测试中 alternate 节点连接超时或无响应（llnl/diasjp 连接超时约 20 秒，dkrz 返回 502），实际成功下载均走 ORNL；早期 1 MB Range 探测约 0.028 MB/s、256 KB 探测约 0.073 MB/s，ORNL 单连接速率低且波动，分段并行显著提升吞吐。
- 资源快照（来自事件日志与清理基准前后测量）：
  - 编排开始时 load `3.21 1.33 0.98`，已用内存 127,207 MB，数据盘可用 20,094,487,666,688 B；
  - 第一次受影响基准后 load `0.76 0.91 0.88`，已用内存 133,503 MB，数据盘可用 20,089,142,898,688 B；
  - 分片样本结束后 load `1.33 0.84 0.75`，已用内存 136,320 MB，数据盘可用 20,086,419,435,520 B；
  - 干净基准前后：load `0.81 0.83 0.75`→`0.44 0.66 0.70`，已用内存 136,815→136,904 MB，数据盘可用 20,086,150,221,824→20,085,765,611,520 B（减少约 384.6 MB，含基准完成字节与开销）。
- `verify --json` 与科学审计（主批暂停后再次执行，结果均为 0 退出、全部通过）：
  - 单流 `verify --level checksum`：`total=1, ok=1, failed=0, checks_pending=0`；`verify --level scientific`：`status=ok`，`variable=sos`，`units=0.001`，`frequency=day`，`calendar=noleap`，`ntime=1460`，`start=2011-01-01 12:00:00`，`end=2014-12-31 12:00:00`，`issues=[]`；`audit --scientific`：`status=ok`。
  - 分片 `verify --level checksum`：`total=1, ok=1, failed=0, checks_pending=0`；`verify --level scientific`：`status=ok`，`variable=sos`，`units=0.001`，`frequency=day`，`calendar=noleap`，`ntime=2190`，`start=2015-01-01 12:00:00`，`end=2020-12-31 12:00:00`，`issues=[]`；`audit --scientific`：`status=ok`。
- 计划-实际对账：两个样本实际 `.nc` 路径、大小和 SHA-256 与 `plan --json`/manifest 逐项一致；`leftover_parts` 均为空；实际文件合计 768,290,241 B。生产基线 4 文件 SHA-256 均与开始时一致（`production_baseline_ok=true`）。

### 3.3 性能基准与可比性限制

`bench_segments.py` 对单流同一文件 URL（307,666,387 B）使用固定 60 秒窗口测量 1/8/12/16 段。第一次基准与随后分片下载期间，私有目录内出现已批准的主批任务（见 3.4），因此第一次基准与两个样本耗时均受并发带宽竞争影响；主批暂停后重跑了一次干净基准：

| 段数 | 第一次（受干扰，60s窗口） | 干净重跑（60s窗口） | 干净聚合吞吐 | 干净相对 1 段 |
|---:|---|---|---:|---:|
| 1 | ok=1/1，1.8 MB，0.03 MB/s | ok=1/1，19.1 MB，wall 61.7s | 0.31 MB/s | 1.00x |
| 8 | ok=8/8，50.6 MB，0.83 MB/s | ok=8/8，97.8 MB，wall 61.3s | 1.59 MB/s | 5.14x |
| 12 | ok=11/12，109.8 MB，1.73 MB/s | ok=12/12，152.3 MB，wall 61.2s | 2.49 MB/s | 8.02x |
| 16 | ok=16/16，50.1 MB，0.71 MB/s | ok=16/16，95.9 MB，wall 66.0s | 1.45 MB/s | 4.68x |

- 干净基准中 12 段最优（约 2.49 MB/s，为单段 8.02 倍）；16 段反而降至 1.45 MB/s，显示 ORNL 端并行过多时出现限速/退化。实际 8 分片段下载吞吐 0.460 MB/s（含文件写盘、校验与同时受主批任务干扰），不能与干净基准 8 段微基准直接等价。
- 可比性限制：单流样本（307.7 MB，historical 2011–2014）与分片样本（460.6 MB，ssp245 2015–2020）为不同大小、不同时期独立文件；两者执行时段节点负载不同；单流与分片/基准在 12:01–12:48 UTC 期间与主批任务并发，吞吐和耗时被污染；后台 job 默认恢复轮次 5 与基准脚本的单 httpx 连接池不完全相同；微基准固定 60 秒窗口不等同于完整文件端到端；绝对值不能直接外推到 100–200 GB 生产批量或其它节点。因此仅将“干净基准的相对分段趋势”作为可靠的阶段性能证据，样本端到端耗时标注为“受干扰观测值”。

### 3.4 主批误停和恢复（UTC）

- 用户已明确批准方案 A。12:01:42 启动三个主任务，排除两个由样本任务负责的文件。
- 12:48，小样本代理沿用了先前的限额，误停监控和以下下载任务，并移走了断点。旧事件文件中的授权判断有误。
  - `884fa5827beb`（CanESM5 `r1i1p1f1` 核心）：`status=cancelled`，`completed_files=1`，`bytes_downloaded=845,519,110`，计划 82 文件；
  - `5ca66ebdaf63`（MRI-ESM2-0 核心）：`status=cancelled`，`completed_files=0`，`bytes_downloaded=750,377,392`，计划 3 文件；
  - `38c5e9e19bba`（UKESM1-0-LL 核心）：`status=cancelled`，`completed_files=0`，`bytes_downloaded=2,280,532,384`，计划 4 文件。
- 12:56，恢复原目录。三份计划的哈希与启动记录一致，恢复队列中的路径、大小、SHA-256 均与原计划一致。保留了已完成的一个主批文件和三组断点。
- 重新启动 CanESM5 `5345b8de0d6d` 和 MRI `a4f10605fad6`。UKESM 首次恢复回退单流，确认服务器支持 Range 后保留单流临时文件，重新启动分片任务 `5678ed21a951`。监控进程按恢复后的新增字节计算均速。由于有人工恢复，本次不能计为全程无人干预。
- 并发期间主批日志显示 12:25:50–12:30:50Z 有 `benchmark_overlap`，300 秒内主批并发产生约 209 MB 写入，平均约 0.696 MB/s；这解释了第一次基准偏低与 `segs=12 ok=11/12`。停止后重复基准恢复正常（见 3.3）。

## 4. 误停时的传输量估算（十进制）

| 项目 | 估算字节数 | 说明 |
|---|---:|---|
| 小样本实际完成 | 768,290,241 B | 两个 SHA-256 已验证文件 |
| 第一次基准（受干扰） | ≈212,300,000 B | 日志 1.8+50.6+109.8+50.1 MB，按完成字节估计；可能有 Range 重试开销 |
| 干净重跑基准 | ≈365,100,000 B | 日志 19.1+97.8+152.3+95.9 MB，按完成字节估计 |
| 已批准主批的逻辑写入 | 3,876,428,886 B | 取消时的任务记录 |
| 合计估计 | 5,222,119,127 B | 含样本、基准和当时主批进度 |

主批与样本合计 91 个不同文件，基准流量另计。

## 5. 用户已批准方案 A，方案 B 未启动

私有目录保留四份 `plan --json`：`plans/main_core_canesm5_r1.json`、`plans/main_core_mri_r1.json`、`plans/main_core_ukesm_r1.json`、`plans/main_ext_canesm5_r2.json`，合并摘要 `state/main_batch_plan.json`。所有计划 `warnings/hints/notices` 为空、`disk_ok=true`、所有文件均有 SHA-256 且每个文件一个 URL。

### 方案 A（推荐，严格同模式/成员/网格/试验可配对核心）

| 模式 | 成员 | 网格 | 试验 | 日期范围 | 文件数 | 字节数 | GB（十进制） |
|---|---|---|---|---|---:|---:|---:|
| CanESM5 | r1i1p1f1 | gn | historical | 1850-01-01..2014-12-31 | 17 | 12,616,105,297 | 12.616105 |
| CanESM5 | r1i1p1f1 | gn | ssp126 | 2015-01-01..2300-12-31 | 29 | 21,967,837,361 | 21.967837 |
| CanESM5 | r1i1p1f1 | gn | ssp245 | 2015-01-01..2100-12-31 | 9 | 6,613,170,193 | 6.613170 |
| CanESM5 | r1i1p1f1 | gn | ssp585 | 2015-01-01..2300-12-31 | 29 | 22,585,425,619 | 22.585426 |
| MRI-ESM2-0 | r1i1p1f1 | gn | historical | 1850-01-01..2014-12-31 | 3 | 13,724,766,164 | 13.724766 |
| UKESM1-0-LL | r1i1p1f2 | gn | historical | 1850-01-01..2014-12-30 | 4 | 9,989,128,383 | 9.989128 |
| **合计** | | | | | **91** | **87,496,433,017** | **87.496433** |

说明：这是严格配对全集，只有 87.496 GB，低于 100–200 GB 下限；MRI-ESM2-0 与 UKESM1-0-LL 只有 historical `sos` 可用，若强行凑到 100 GB 需引入成员不匹配或无 `tos` 配对文件，本方案不做无依据填充。

### 方案 B（可选，达到 100–200 GB 目标但含成员不匹配）

在方案 A 基础上追加 CanESM5 第二成员 `r2i1p1f1` `gn` 的 `historical,ssp126,ssp245,ssp585`：44 文件，32,463,963,065 B（32.463963 GB）；日期范围 historical 1850-01-01..2014-12-31（17 文件，12.615340 GB），ssp126/ssp245/ssp585 均为 2015-01-01..2100-12-31（各 9 文件，分别 6.608886 / 6.612266 / 6.627471 GB）。

- 合计：**135 文件，119,960,396,082 B = 119.960396 GB（十进制）**。
- 明确限制：已有生产 `tos` 只有 CanESM5 `r1i1p1f1`，没有第二成员 `tos`；方案 B 中这 44 个文件不能算作严格同成员 `tos-sos` 配对，只适合作为同模式同网格同时期的集合不确定性补充，不能替代方案 A 的直接配对核心。

## 6. 阻碍、人工干预与额外脚本

- 实际阻碍：
  1. 共享服务上存在其他用户/上一轮任务，未干扰它们；私有运行目录避免共享缓存/job 冲突。
  2. 节点可用性差：llnl/diasjp 连接超时，dkrz 502，实际仅 ORNL 可用且单连接慢，故采用后台 job + 编排等待 + 恢复轮次，不空等。
  3. 系统 venv 的 cmipget 环境有 CLI 依赖但缺少科学审计需要的 `netCDF4`；已用只读组合包装器 `bin/cmipget-science` 调用已有 conda 科学栈与私有 venv 的 cmipget 依赖，不改动系统环境或仓库代码。直接导入测试出现 NumPy 1.x/2.x 与 pyarrow 的 ABI 警告，但 `import netCDF4, xarray, cmipget` 成功，所有 `verify`/科学审计命令实际 0 退出、无错误 stderr。
  4. 启动独立编排器时 `nohup` 子进程继承原 SSH 会话标准输出，导致首次 SSH 会话等待；确认编排器在后台独立运行后未重复启动。
  5. 样本任务未收到更新后的授权信息，误停主批，详见 3.4。
  6. 干净基准首次误用了 `$RUN/scripts/benchmark/bench_segments.py` 路径（脚本在 `$RUN/repo/scripts/`）且 `df --output` 参数在 Group 系统不支持；改为正确路径与 `df -PB1` 后成功执行。
- 人工干预包括隔离环境配置、任务编排、恢复断点、更新监控与重测基准。
- 本轮创建的额外脚本（均在私有运行目录，不是仓库代码）：
  - `bin/cmipget`：私有环境变量包装的 CLI；
  - `bin/cmipget-science`：科学验证/审计包装器；
  - `scripts/orchestrate_phase356.sh`：顺序执行单流等待→验证→基准→分片启动与等待→双目录验证/审计→生产基线核对/最终摘要；
  - 主批使用 `scripts/orchestrate_main_resume.py` 监控。
- 状态/日志/摘要：`state/phase356_events.log`、`state/phase356_status.json`、`state/phase356_final_summary.json`（样本编排完成时快照）、`state/phase356_final_metrics.json`（最终指标与预算）、`state/incident_unconfirmed_main_batch.json`、`logs/bench_segments_clean.log`、`logs/bench_segments.log`、`state/final_*`。

## 7. 核查方式

在 Group 服务器执行以下只读/私有命令（路径为私有运行目录，不触碰生产）：

```bash
RUN=<PRIVATE_RUN_DIR>
cat $RUN/state/phase356_final_metrics.json
cat $RUN/state/phase356_final_summary.json       # 样本编排完成时快照（早于主批误停，以 final_metrics 为准）
cat $RUN/state/incident_unconfirmed_main_batch.json
tail -n 40 $RUN/state/phase356_events.log
cat $RUN/logs/bench_segments_clean.log
cat $RUN/jobs/cd151ac70e18/job.json              # 单流样本 completed
cat $RUN/jobs/b13f497cf31d/job.json              # 分片样本 completed
cat $RUN/state/main_core_progress.json
cat $RUN/state/main_core_launch.json
cat $RUN/state/final_verify_single_checksum.json
cat $RUN/state/final_verify_single_science.json
cat $RUN/state/final_verify_segmented_checksum.json
cat $RUN/state/final_verify_segmented_science.json
cat $RUN/state/final_audit_single.json
cat $RUN/state/final_audit_segmented.json
find $RUN/data/sample_single $RUN/data/sample_segmented -type f -name '*.nc'
find $RUN/data/sample_single $RUN/data/sample_segmented -type f \( -name '*.part*' -o -name '*.seg' \)
```

- 核对点：`verify` 两个 sample 的 checksum 均 1/1 ok、failed=0、checks_pending=0；scientific 均 `status=ok`、`issues=[]`、`ntime=1460/2190`；scientific audit 均 `status=ok`；实际文件大小/SHA-256 与计划一致；样本目录无 `.part/.seg`；生产基线 4 文件 hash 未变。

## 8. 代码检查与仓库状态

- 本轮未修改 `src/`、`tests/` 或 `scripts/` 代码；仅新增本说明文档，不提交、不推送。因此未触发代码修改后的 `ruff check src tests scripts` / `pytest -m 'not live'` 要求；若后续需要修改代码再执行并记录。
