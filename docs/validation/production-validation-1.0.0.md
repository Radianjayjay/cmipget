# cmipget 1.0.0 验收记录

2026-12-28 在 Linux（Python 3.14.7）上构建 `cmipget-1.0.0-py3-none-any.whl` 与源码包（均通过 `twine check --strict`），并在全新隔离虚拟环境中完成全链路真实测试。

## 1. 48 小时 ESGF 公网长测（2026-12-25 – 12-27）

- 连续运行 `48.0057` 小时，覆盖 NCI、CEDA、DKRZ、ORNL 节点。
- 终态结果：0 次 Worker 异常崩溃、0 次损坏写入；主测试 4 批全通过、2 批部分完成（独立 `cmipget verify` 均 100% 校验通过）、对照批次 1/1 通过。
- 长测暴露的 S01–S06 边界问题（分层节点诊断、单探针冷却恢复、分段回退无损保留连续前缀、部分完成终态统计）全部在 1.0.0 中修复并加入自动化回归测试。

## 2. Linux 64 MiB 资源基准（五次运行中位数）

| 模式 | 耗时（秒） | CPU（秒） | 峰值 RSS（KiB） | 写入字节 | 写入系统调用 |
|---|---:|---:|---:|---:|---:|
| 分段直写（4 并发） | **0.766** | **0.305** | 60,512 | **67,374,869** | **196** |
| 单流批量写入 | **0.851** | **0.308** | 57,336 | **67,308,842** | **160** |

相较旧版合并分段（`1.856 s` / `1.602 s CPU` / `134.6 MB` / `760 calls`），耗时降低 **58.7%**、CPU 时间降低 **81.0%**、磁盘写入量降低 **49.9%**、写入系统调用减少 **74.2%**。

## 3. 隔离 Wheel 真实端到端验收

- **自动化测试与静态检查**：`ruff check src tests scripts` 0 错误；`mypy --ignore-missing-imports` 对核心公开模块（`models.py`、`client.py`、`output/{citation,report,exporter}.py`、`mcp/`、`discovery/catalog.py`）0 错误；`pytest -m "not live"` **353/353** 通过；`pytest -m live` 公网 CMIP7 + CMIP6 联测 **1/1** 通过（16.34 秒）。
- **分层诊断**：隔离环境执行 `cmipget doctor --json`，`discovery.west.esgf.io`、`discovery.east.esgf.io`、`esgf.nci.org.au`、`esg-dn1.nsc.liu.se` 均返回 HTTP 200。
- **论文引用与确定性复现闭环**：真实下载 CMIP7 `ACCESS-ESM1-6 historical fx sftlf`（`142,931 B`，SHA-256 `c9ff1e03e86a2d63e9d97636b9352a3a3dbbe26408eed43427b2ac4bbde9935d`）→ `cmipget verify` 1/1 通过 → `cmipget cite --format bibtex --lock cmipget.lock` 生成 BibTeX 与锁文件 → `cmipget reproduce cmipget.lock --freeze` 解析公网实时副本并批准冻结计划成功。
- **Web 下载中心与 MCP**：Headless Chromium 打开本地 `cmipget dashboard`，验证严格 CSP（`style-src 'self'` 无 `'unsafe-inline'`）、`Server: cmipget` 与 0 控制台/页面报错；`check_preview.py` 与 `check_overview.py` 全部 6 档视口（320px–1440px）通过；MCP stdio 实测注册 24 个工具，验证 `summary_only` 裁剪与 `CMIPGET_ALLOWED_ROOTS` 沙箱拦截。
