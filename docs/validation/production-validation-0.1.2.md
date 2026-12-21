# cmipget 0.1.2 验收记录

2026-12-19 在 Group 私有运行目录复用方案 A 的三个原始计划和五份清单。未移动、改写或重新下载 NetCDF 文件。新版对账独立运行，原 0.1.1 编排器的失败记录保留。

## 方案 A

在 Group 的 `<PRIVATE_RUN_DIR>` 下使用 0.1.2 工作区快照执行以下操作。

```bash
cmipget reconcile data/main_batch/*_r1 data/sample_single data/sample_segmented \
  --plan plans/main_core_canesm5_r1.json --plan plans/main_core_mri_r1.json \
  --plan plans/main_core_ukesm_r1.json --scientific --json
```

本次重新读取全部 87,496,433,017 字节，91/91 个文件通过 SHA-256 对账。缺失、清单多余项、失败和待校验均为 0。科学审计检查了 91 个文件，无异常、混合成员或网格，也没有缺少计划内试验。CanESM5 包含 historical、ssp126、ssp245、ssp585，另外两个模式只要求 historical。

原始输出保存在该运行目录下的 `tmp/recheck012.Uom2tkb7/result.json`，SHA-256 为 `d86fa69e334e303a9f34cf3e9b0b33f190a16bb3e10587fe647c0274d757a144`。

## 构建与检索

- 78 项离线测试通过，排除 1 项在线测试。Ruff 检查、格式检查和 25 个源文件的 mypy 检查通过。
- 隔离安装 0.1.2 wheel 后验证内置 Skill。以 CSV 查询 CanESM5 historical 的 2011–2014 年日海表盐度，West 返回一个 307,666,387 字节的文件。IDM 文本与配套 CSV 的网址和摘要均与计划一致。未验证 Windows IDM 客户端导入。

## 计划审批和下载中心

- 通过真实索引创建并查看上述 CanESM5 计划，未批准或执行。针对该计划运行 doctor，West、NCI 和 LIU 返回 HTTP 200，East、DKRZ 和 IPSL 连接超时，LLNL 和文件节点 ORNL 连接失败。该网络下的结论是 review，检索成功无法证明文件可下载。
- 使用本机临时任务，在 Chromium 的 375、820 和 1440 像素宽度下检查任务显示、事件回放、镜像视图、无效 NetCDF 的审计提示和刷新恢复。未在 Windows 或 macOS 上实测防休眠。
- 对账支持原始计划及 plan create 输出的 JSON。对账只核对文件内容，不授予执行权限。

## 无人值守测试中断

2026-12-19 17:17:59 最后记录为第 55 轮，累计 16,343.7 秒。该轮断言通过，累计运行未达 72 小时。进程已退出，日志未记录退出原因。

北京时间 2026-12-19 12:45 启动本机回环 HTTP 测试。每轮预置 4096 字节断点，首次响应停滞，自动重试后核验内容，再提交同一计划并断言没有新增请求。约每五分钟重复一轮。只有最后一轮累计运行达到 72 小时且所有断言通过，日志才会出现 `passed=true`。测试期间 worker 从工作区加载代码。本次不计为固定发行包的 ESGF 连续 72 小时验收。

复现时使用不存在的新目录。

```bash
PYTHONPATH=src python scripts/validation/soak.py /path/to/new-run
```

## 2026-12-19 真实 ESGF 下载

使用隔离安装的 0.1.2 wheel（SHA-256 为 `7ca6f05d074dbaef07a91e32e7a940f680dc3a5b985766fdc7102ef09cf27587`）。项目在线测试通过，耗时 53.83 秒，分别用普通和分段方式下载并核验了同一份 1,522,111 字节的样本。以下主批次独立计数。

两组均为 historical、tas、月均、r1i1p1f1，清单记录的下载节点为 esgf.nci.org.au。

| 项目 | 模式 | 索引 | 时间范围 | 文件 | 字节 |
|---|---|---|---|---:|---:|
| CMIP7 | ACCESS-ESM1-6 | STAC | 1850-01 至 2021-12 | 18 | 128,209,659 |
| CMIP6 | ACCESS-CM2 | Solr | 1850-01 至 2014-12 | 1 | 148,190,686 |

- 首次下载 19 个文件，跳过、失败、待校验各 0 个。两份清单与原计划对账通过。独立按计划重算 SHA-256，并读取全部 tas 数值，未发现掩码或非有限值。两组时间轴分别为 2,064 和 1,980 个连续月份，无缺月或重复。
- CMIP6 四个分段暂停后共保留 21,853,360 字节。恢复后收到 126,337,326 字节，报告中的浪费字节为 0。两个任务重跑均跳过所有已校验文件，新增文件传输 0 字节，随后再次校验通过。
- CMIP7 在线审计返回 18 个 current。CMIP6 初次 STAC 检索为零，联合检索通过 Solr 找到文件。自动和 West 在线审计均报 not_found，复查 Solr 仍返回 v20191108 和相同 SHA-256。修复前的审计只向 STAC 查版本，无法据此判断该 Solr 数据集已撤回或已被替代。
- 本机证据保存在项目下的 `.cmipget-jobs/live012-xnWiUt2X/`，包括计划、任务日志、两份 manifest、独立检查脚本及对账结果。此次为短时在线测试，未覆盖 72 小时连续运行。

## 2026-12-19 多索引修复后复验

隔离安装修订后的 0.1.2 wheel（SHA-256 为 `b08a232501a480344d2bac924f4600f48d6b8ea7e8a53a540d7cebc38514f46e`）。离线测试 79 项通过，排除 1 项在线测试。Ruff、格式检查和 mypy 通过。

- 对 ACCESS-CM2 historical 月均 tas 重新执行计划，未启用 `--solr-search`。STAC 无匹配后自动联合 Solr，定位到同一文件，跳过 1 个，待下载 0 字节。
- 在线审计确认 CMIP6 的 v20191108 与文件名、SHA-256 一致，1 个 current。CMIP7 返回 18 个 current。两组错误数均为 0。
- 复用原始数据和两份计划重新执行科学审计与 SHA-256 对账，19/19 通过。没有重新下载数据。修复前的日志保留，复验输出位于上述本机目录的 `audit-fix/`。

## 2026-12-19 本地 Web 工作区

隔离安装集成后的 wheel（SHA-256 为 `57b9f256cff15fde609bc7b67695886a6e9a7b5a8268be44e40772ad74c3de43`）。79 项离线测试通过，排除 1 项在线测试。Ruff、格式检查、mypy 和 JavaScript 语法检查通过。

- Chromium 使用真实 CMIP6 ACCESS-CM2 historical 月均 tas 检索，Solr 补查成功，本地已有的文件无需再次下载。在 375、820、1360 像素宽度检查八个视图，测试语言切换、本地校验、科学审计与 HTML 报告下载。
- 独立测试用本机 HTTP 服务提供 12,288 字节的样本，替换检索结果后从网页批准计划、刷新、启动后台任务、接收文件、导出快照并通过 SHA-256 校验。本次未从 ESGF 重新下载文件。
- API 测试覆盖未授权请求、跨目录访问、危险设置、未审批启动、额外容量确认及重复启动。未在 Windows 和 macOS 上验证。
