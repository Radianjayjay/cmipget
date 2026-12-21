# cmipget 0.1.1 真实生产验收报告（Phase 1 / 2 / 4）

日期：2026-12-16
范围：在共享生产归档的只读副本上执行 Phase 1、Phase 2、Phase 4，并补充可复用的隔离验收脚本。未启动 Phase 3 / 5 / 6，未下载真实数据，未修改生产清单、缓存、任务、日志或运行环境，未提交或推送仓库改动。

> 内部信息处理：本报告不记录 SSH 用户名、主机名、密钥、IP 等内部敏感信息。运行机通过 `ssh <HOST>` 只读访问生产归档 `<ARCHIVE_DIR>/`；本次私有验收目录为 `<PRIVATE_RUN_DIR>/`，与生产归档隔离，使用独立 cache/jobs/status/logs，权限为仅运行用户可读。

## 1. 结论摘要

| 检查项 | 状态 | 核心结果 |
|---|---|---|
| Phase 1 基线、接管、存量一致性 | 已完成 | 权威清单 2031 文件、26 模式 × 4 试验、1,838,116,491,940 B（1711.879384 GiB）；本地存量 2031 文件大小/路径零缺失、零多余、零大小不符；接管计划 `bytes_to_download=0`，2031 文件全部复用。 |
| Phase 1 逐文件校验与科学审计 | 已完成，科学审计为 `review` | 2,031 个文件全部通过 SHA-256、大小和 NetCDF 可读性检查。两个模式共 6 处日历变更，见第 3.3 节。 |
| Phase 2 真实 ESGF 元数据检索对照 | 已完成 | west/auto 召回 195/2031（9.60%），east 检索 60s 超时失败，joint Solr 召回 2031/2031（100%），按数据集 ID 复核后有 51 个版本差异、13 个 checksum 差异和 22,292 个额外元数据文件；CMIP7 STAC 元数据样例检索成功。 |
| Phase 4 隔离故障与恢复 | 已完成 | 10/10 场景通过，0 失败；全部在私有临时目录、模拟服务和小副本中运行，临时目录已清理（`tmp_dir_cleaned=true`）。 |
| 本地静态检查与离线测试 | 通过 | `ruff check src tests scripts` 通过；`pytest -m "not live"`：62 passed，1 deselected。 |

## 2. 实施方式与隔离边界

- 私有目录 `<PRIVATE_RUN_DIR>/` 位于生产目录之外，内含本次运行脚本快照、日志、Phase 1/2/4 结果和独立的 `tmp/`。
- 生产侧只做只读 `stat` / 清单读取 / 顺序读取校验，不写生产清单、状态、临时文件或任务；Phase 1 启动时记录权威清单 SHA-256，完成时会再次比对 `production_manifest_unchanged`。
- Phase 1 使用单进程顺序读取，`nice -n 19`、`ionice -c 3`（idle）；不复制 TB 级数据，仅生成私有接管清单和小型检查记录。
- 可复用脚本：[`scripts/validation/validate_production_0_1_1.py`](../../scripts/validation/validate_production_0_1_1.py)，支持 `phase1`、`phase2`、`phase4`、`status` 和仅供 Phase 4 使用的隐藏 `child-interrupt` 子命令。验收命令示例：

```bash
# 本地准备（不修改生产数据）
PYTHONPATH=src python3 scripts/validation/validate_production_0_1_1.py phase1 \
  --run-dir <PRIVATE_RUN_DIR> --incoming <ARCHIVE_DIR>

PYTHONPATH=src python3 scripts/validation/validate_production_0_1_1.py phase2 \
  --run-dir <PRIVATE_RUN_DIR> --incoming <ARCHIVE_DIR>

PYTHONPATH=src python3 scripts/validation/validate_production_0_1_1.py phase4 \
  --run-dir <PRIVATE_RUN_DIR> --incoming <ARCHIVE_DIR>
```

## 3. Phase 1：基线、存量接管与完整性检查

### 3.1 权威清单与原始校验和

来源：`<ARCHIVE_DIR>/manifests/file_manifest.json`
- SHA-256：`e8ff5161929fb210be11ad227c83b7f0a29b161a4d6db5c1dd8c3f158e682280`
- 大小：5,072,521 B，mtime：2026-12-15T14:39:02Z
- 条目：2031；唯一文件名 2031；唯一 SHA-256 校验和 2031
- 科学范围：26 个 source_id、4 个 experiment_id（historical / ssp126 / ssp245 / ssp585）、104 个模式×试验组合；变量仅 `tos`，表仅 `Oday`
- 总大小：1,838,116,491,940 B（1711.879384 GiB）；全部条目 `checksum_type=SHA256`，非法校验和 0，重复路径 0，`selected=true` 2031，`download_status=VERIFIED` 2031，`verification_status=VERIFIED` 2031
- 17 个模式存在多个版本记录；这是清单本身的版本选择状态，不是错误（后续 Phase 2 版本差异需结合该版本选择解释）。

#### 自算基线（非原始校验和）

对生产 `data/` 做只读元数据扫描（不读取大文件内容、不复制数据）得到：
- 磁盘 `.nc` 文件 2031 个，总大小 1,838,116,491,940 B；相对权威清单 missing=0、extra=0、size_mismatch=0、residue=0、symlink=0。
- 该结果只证明文件集合与大小一致；逐文件内容完整性由后续 SHA-256 读取校验独立证明，未用自算值冒充清单中的原始校验和。

### 3.2 生产清单/状态交叉核对与存量接管

- 生产 `manifests/manifest.json`：476,954 B，SHA-256 `98a23e3fc1545bbedaf47c13d3df068ab1f8e6d5ededd709b7360e7b70cfed8d`；含 502 文件，全部 502 个均与权威清单 SHA-256、大小一致，是权威清单的子集，0 个未知条目。只核对现有生产 manifest 的 502 条子集；不完整覆盖由权威清单 2031 条和接管清单补齐。
- 生产 `state/download_state.json`：1,163,071 B，SHA-256 `a664ec1e882bb9f46cb5e5eca64d4d7fc08c5420cfabf5f7fd4fff254781eebb`；2031 条全部 `VERIFIED`，无未知 ID，`checksum_note` 与权威校验和无不一致。发现 2 个条目 `bytes=0`（EC-Earth3 historical r1i1p1f1 gn 1949/1950 两文件），但对应文件在磁盘存在且大小与权威清单完全一致；`bytes` 字段不是文件大小字段（状态 schema 语义差异），不构成完整性失败。
- 其他基线文件 SHA-256 记录在私有 `phase1/baseline.json`：`manifests/discovery_result.json` 135,706 B；`manifests/esgf_datasets_raw.json` 5,617,456 B；`scripts/run_cmipget.py` 14,320 B；`reports/integrity_audit.json` 208,995 B；`README.md` 2,201 B。
- 既有日志（只读）：最新 `logs/cmipget-repair5-20261215.log` 结尾 `2026-12-15T22:39:02 FINISHED verified=2031/2031 failed=0 queued=0 blocked=0`；历史修复轮次日志未改动。
- 存量接管：私有接管清单生成于 `phase1/adopted/manifest.json`，结果 `total_files=2031, files_reused_local=2031, files_skipped=2031, files_to_download=0, bytes_to_download=0`；`size_only` 核验 2031/2031 ok、failed=0。未向生产目录写入或移动任何文件。
- 证据文件：`phase1/baseline.json`、`phase1/adopted/manifest.json`、`phase1/checks.jsonl`、`logs/phase1.log`、`status.json`。

### 3.3 全量校验结果

2026-12-16 16:39 至 18:52（香港时间），后台任务读完 1,838,116,491,940 字节。2,031 个文件的 SHA-256 和大小均与生产清单一致，NetCDF 可读性检查全部通过。生产清单校验前后的 SHA-256 一致。

科学审计标记了 6 个文件，均为 historical 转入 ssp126、ssp245、ssp585 时的日历变化。两个模式的历史末条记录均为 2014-12-31 12:00，情景首条均为 2015-01-01 12:00。交界处没有缺日。审计未报告缺失试验或混用成员、网格。

- EC-Earth3-Veg 从 `standard` 切换至 `proleptic_gregorian`，涉及三个 2015 年文件。
- NESM3 从 `standard` 切换至 `noleap`，涉及三个 2015–2049 年文件。跨模式按日比较前需统一处理闰日。

### 3.4 核对最终结果

```bash
# 查看最近进度日志
ssh <HOST> 'tail -n 20 <PRIVATE_RUN_DIR>/logs/phase1.log'

# 查看最终结果摘要
ssh <HOST> 'python3 - <<"PY"
import json
from pathlib import Path
s=json.loads(Path("<PRIVATE_RUN_DIR>/phase1/summary.json").read_text())
for k in ["status","sha256_mismatch_count","size_mismatch_count","readability_counts","scientific_audit","production_manifest_unchanged","finished_at"]:
    print(k, s.get(k))
PY'
```

若状态为 `failed`，`status.json` 会保留 `error` 与 `failed_at`，且 `logs/phase1.log` 有堆栈说明；在确认进程已退出、`phase1.lock` 释放前不要启动第二个 Phase 1。

## 4. Phase 2：真实 ESGF 元数据检索对照

仅查询元数据，不下载数据文件；期望集合为权威清单 2031 个文件（26 模式 × 4 试验）。检索采用真实 ESGF STAC 与 CMIP6 Solr 联合发现，Phase 2 总耗时约 9 分钟（其中 joint Solr 检索约 478 秒）。结果文件：`phase2/summary.json` 与 `phase2/cmip6_{west,east,auto,joint_solr}.json`。

| 模式 | 结果 | 耗时 | 数据集 | 唯一文件 | 召回 | 缺失 | 额外 | 版本不符 | checksum 不符 | size 不符 | 多 URL 副本 | 重复行 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| west STAC | ok | 6.115s | 296 | 1789 | 195/2031 (9.60%) | 1836 | 1594 | 6 | 4 | 4 | 9 | 9 |
| east STAC | **失败** | 60.081s | 0 | 0 | 0/2031 | 2031 | 0 | — | — | — | — | — |
| auto | ok | 4.485s | 296 | 1789 | 195/2031 (9.60%) | 1836 | 1594 | 6 | 4 | 4 | 9 | 9 |
| west + CMIP6 Solr | ok | 477.821s | 1080 | 24323 | 2031/2031 (100%) | 0 | 22292 | 51 | 13 | 13 | 19373 | 30 |

要点：

- **west / auto**：auto 实际回退/选择的节点结果与 west 相同；召回率低（195/2031），记录到 `node_dist` 以 ORNL 等节点为主，并返回 1594 个清单外文件。召回缺失主要来自 west 索引覆盖与版本/节点范围差异，不等价于生产文件缺失。发现 6 个版本差异（CESM2-WACCM、KIOST-ESM 等）及 4 个 checksum/size 差异（均为 KIOST-ESM historical + ssp126/245/585）。元数据字段不一致 0。9 个文件带多 URL 副本。
- **east**：STAC 检索在 60s 超时后抛出 `RuntimeError: STAC search failed on all nodes for cmip6:`（客户端错误信息未附带底层异常细节），因此 east 端点的实际召回与元数据完整性**未测出**。补充只读探测 `GET https://discovery.east.esgf.io/collections/CMIP6` 在约 8.09s 返回 HTTP 200，表明节点可达，失败点位于本次 `/search` 请求超时/稳定性，而非域名不可达。未对 east 注入故障或重试风暴。
- **联合 Solr** 找到全部 2,031 个目标文件名。原始结果记录了 1,834 个版本差异。复核时，从保存的 `files_map` 中取各数据集 ID 末尾的版本号，去掉前缀 `v` 后与生产清单逐项比较。全部目标 ID 都有版本号。原有差异中，1,783 项来自文件版本 `v1` 与数据集日期版本混用。例如 ACCESS-CM2 的数据集 ID 以 `v20191108` 结尾，与生产清单一致。表中采用复核值，原始 JSON 仍保留。
- 其余 51 项版本不同，其中 38 项 SHA-256 相同，13 项 SHA-256 不同（KIOST-ESM 4 项，NorESM2-MM 9 项）。这些是实时索引与原始清单的差异。判断本地文件是否损坏须以对应版本的原始校验和为准。
- **CMIP7 检索探针**（仅元数据）：
  - 定向 `tos` 元数据检索成功：匹配总数 1510，返回样例 5 条，节点 west，耗时 11.685s；
  - 广域 CMIP7 元数据检索成功：匹配总数 174,459，返回样例 5 条，节点 west，耗时 1.223s；
  - 样例包含 MIP-DRS7 CMIP7 数据集（变量含 tos/huss/mrsol 等），证明 CMIP7 STAC 检索链路可用。仅验证检索能力，未下载真实 CMIP7 数据，未验证完整清单召回。

## 5. Phase 4：隔离故障与恢复场景

执行环境：Group 私有目录 `<PRIVATE_RUN_DIR>/phase4/` 下的隔离临时工作区，使用本地模拟 HTTP 服务和独立小副本，复用已有下载器/分片/恢复/合并逻辑；不向共享环境注入故障，不终止其他进程。结果：`phase4/results.json`，完成时间 2026-12-16T08:40:11Z，**10 passed / 0 failed**，`tmp_dir_cleaned=true`。

| 场景 | 注入/验证点 | 结果 |
|---|---|---|
| `process_interrupt_and_range_resume` | 子进程下载中被 SIGKILL，随后按 Range/断点恢复，最终大小与 SHA-256 一致，journal 记录 `INTERRUPTED` | passed |
| `network_404_timeout_429` | 模拟 404、超时、429 限流，验证重试/回退和最终恢复 | passed |
| `merge_cancel_holds_write_lock` | 合并过程中取消，验证写锁持有/释放语义与 part 文件保留 | passed |
| `same_size_tamper_detection` | 同大小本地篡改及服务端单次损坏，验证 SHA-256 检测与重试恢复 | passed |
| `cross_version_segments` | 跨版本/跨数据集分片拼接，验证旧分片校验和拒绝并重新获取新版本 | passed |
| `corrupt_manifest_recovery` | 损坏清单，验证从备份/恢复机制重建并 verify 成功 | passed |
| `missing_dependencies` | 缺少验证依赖（如可选 NetCDF 库），验证报错清晰、不破坏已完成产物/状态 | passed |
| `processed_artifact_safety` | 已处理产物被修改，验证拒绝覆盖/误删并保留安全校验 | passed |
| `exclusive_write_lock` | 第二个写入者抢占，验证被拒绝且原锁释放后可继续 | passed |
| `insufficient_disk_space` | 模拟磁盘不足规划，验证创建目标前拒绝且不发起下载请求 | passed |

## 6. 测试、静态检查与仓库状态

- 本地环境使用仓库虚拟环境执行：
  - `ruff check src tests scripts`：通过。
  - `.venv/bin/pytest -m "not live" -q`：**62 passed, 1 deselected**（16.53s）。
- 未执行 live 测试（`-m "not live"` 排除），真实 ESGF 验证由上述 Phase 2 只读探针覆盖。
- 本次未增加真实数据下载任务；未执行 Phase 3 / 5 / 6；未修改或提交现有未完成工作；不提交、不推送。

## 7. 未完成项与受限说明

1. **科学审计**保留 6 条日历变化提示。校验未改写原始时间轴，具体闰日处理方案由后续分析决定。
2. **east 检索超时**：本次只得到失败结果 60s 超时与后续集合端点 200 探测，无法给出 east 召回/版本/副本统计；未通过更改网络或对服务端重试来掩盖该失败。
3. **联合 Solr 版本差异**已按数据集 ID 复核。保留生产版本，未经确认不得用检索到的同名文件覆盖。
4. **CMIP7 仅元数据探针**：未验证 CMIP7 完整数据集枚举、下载、导出或阶段 3/5/6 流程。
5. **Phase 4 范围**：全部为隔离模拟服务/小副本环境下的故障注入结果，不代表生产网络或生产存储上的破坏性故障演练；部分依赖缺失和磁盘不足由隔离脚本条件模拟。未触碰生产数据、清单、缓存、任务或运行环境。
