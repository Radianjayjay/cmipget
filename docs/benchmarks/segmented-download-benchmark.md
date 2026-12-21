# 分块下载并发测速日志（CMIP6 tos / ESGF-NG）

- 日期：2026-11-30
- 目的：回答「分 8 段能否加速」，为分块下载开发提供可复现的实测依据
- 测试机：Group 服务器，`/data/incoming/CMIP6_Tos`，主下载任务 PID 316918 全程在跑
- 数据节点：`esgf-node.ornl.gov`（主力）、`esgf3.dkrz.de`（对照）

## TL;DR

**能加速，但当前生产配置已接近并发饱和点，单纯加段数收益有限。**

- 单连接被节点限速在 ~20–100 KB/s；多开 HTTP Range 连接可近似线性叠加到 16 段。
- 8 段相对 1 段约 **10.7x**，16 段约 **22.6x**，24 段 25.8x 但开始丢连接。
- 生产任务当前是 `concurrency=3 × segment_count=8 = 24` 条并发连接，实测稳态 **1.4–1.7 MB/s**。测试用的 `curl` 每条连接都新建 TCP+TLS，绝对值只有 0.25 MB/s（8 段），**绝对速度不可外推，只有相对倍数可靠**。
- 真正值得开发的不是继续堆段数，而是连接复用、跨镜像分段、以及按主机限速自适应调段。

## 1. 生产任务配置（对照基线）

`scripts/run_cmipget.py`（部署在 Group 服务器，非本仓库）中的 `DownloadConfig`：

```python
DownloadConfig(
    concurrency=3,
    segmented=True,
    segment_count=8,
    segment_min_bytes=32 * 1024 * 1024,
    connect_timeout=20.0,
    read_timeout=90.0,
    min_speed_bps=10_000,
    stall_seconds=45.0,
    max_retries=3,
    verify_checksum=True,
    solr_fallback=True,
    persist_host_stats=True,
)
```

- 单 OS 进程 + `asyncio`，21 线程，无子进程；`fcntl.flock` 独占锁。
- 批次间串行（`for batch: await client.download(...)`），批次内 `concurrency=3` 个文件并发，每文件 8 个 Range 分段。
- 日志只在批次结束写 `BATCH_DONE`，下载过程中静默属正常，不要误判为卡死。

## 2. 测试方法

同一 URL、同一文件、不同并发段数，固定时间窗口内统计聚合吞吐。每组总字节相同，各段使用**互不重叠**的 Range。

| 轮次 | 窗口 | 客户端 | 结果 |
|---|---|---|---|
| 1 | 10s/组，32MB | 系统 `curl` | 全部 `000`，作废 |
| 2 | 25s/组，300MB/段 | `curl -k` | 大量 `416`，作废 |
| 3 | 20s/组，100MB/段 | `curl -k`，合法 Range | **有效** |

### 踩过的坑（复现时务必避开）

1. **系统 `curl` 的 NSS CA 库过旧**，不认 ORNL 的 `SSL.com TLS Issuing RSA CA R1` 链，报 `NSS error -8179` / `curl (60)`，返回码 `000`。项目自带 venv 的 `httpx`（走 certifi）正常返回 `206`。绕法：`curl -k`；正式开发请用 `httpx`，不要改系统 CA。
2. **Range 越界会返回 `416`**：第 2 轮固定 `300MB × 16 = 4.8GB`，超过部分小文件实际大小。必须按文件真实 `size_bytes` 计算 Range。
3. **窗口太短会被 TLS 握手吃掉**：10s 窗口里慢启动占比过高，1 段只跑到 0.02 MB/s。至少 20s，且要用连接池复用长连接。
4. **大 Range + 短超时会挂死**：`httpx` 读取 16MB/段时 24 段那组 >200s 未返回，被硬超时截断且无输出（Python 缓冲）。用 `-u` + `flush=True`，或固定窗口 + `--max-time`。

## 3. 有效结果（第 3 轮）

- 文件：`tos_Oday_CESM2-WACCM_ssp126_r1i1p1f1_gn_20150102-21010101.nc`，7.79 GB，`esgf-node.ornl.gov`
- 每组 20 秒，每段 100 MB（24 段共 2.4 GB < 7.79 GB，无 `416`）
- 每组间 `sleep 1`；测试期间主任务仍在下载，存在带宽争抢

| 段数 | 聚合吞吐 | 相对 1 段 | 单连接区间 | HTTP 状态 |
|---|---|---|---|---|
| 1 | 0.02 MB/s | 1.00x | 0.023 | 206 ×1 |
| 8 | 0.25 MB/s | **10.72x** | 0.020–0.097 | 206 ×7, 000 ×1 |
| 16 | 0.52 MB/s | **22.60x** | 0.016–0.100 | 206 ×16 |
| 24 | 0.60 MB/s | 25.77x | 0.016–0.064 | 206 ×17, **000 ×7** |

第 1 轮（10s 窗口）与第 3 轮倍数关系一致：4 段 6.6x、8 段 8.6x、16 段 15.4x。第 2 轮 dkrz 对照虽因 `416` 作废，但 8 段 0.09 → 16 段 0.18 MB/s 的翻倍趋势相同。

## 4. 结论

1. **瓶颈是「每连接限速」，不是本机 CPU/磁盘/带宽**：单连接 ~20–100 KB/s，加连接近似线性到 16 段；24 段收益递减且 7/24 连接失败（`000`），说明节点侧有并发连接数或速率配额。
2. **8 段有效，但不是最优点**：16 段约为 8 段的 2 倍；24 段不稳。
3. **生产已到饱和区**：`3 × 8 = 24` 连接对应实测 1.4–1.7 MB/s，与测试 24 段 0.60 MB/s 的差距来自 `curl` 反复握手 vs `httpx` keep-alive 复用。因此**不能据此断言「把 8 改 16 就能翻倍」**；若瓶颈是节点全局配额，加段无收益。
4. 7 个 `FAILED` 的成因（分段 stall 45s、503、peer closed connection）与段数增多直接相关，加段会放大失败率。

## 5. 局限（请勿过度外推）

- `curl -k` 绕过证书校验，与主任务 `httpx`+certifi 路径不同。
- 每条 `curl` 连接独立新建，未复用 keep-alive；**绝对值偏低且不可外推**，仅相对倍数可信。
- 测试与主任务并行，存在带宽争抢；不同时段节点负载波动大。
- 未测「跨多个镜像各分段」，而这恰是 `downloader.py` 已实现的路径（`try_urls` 中 `distinct` 主机选择）。
- 未测长时稳态（每组仅 20s），未测 `segment_count=16` 在真实 7 GB 文件上的端到端耗时。

## 6. 给开发 agent 的落点

### 代码入口（本仓库）

| 位置 | 作用 |
|---|---|
| `src/cmipget/models.py:236` | `DownloadConfig`；`segment_count` 默认 4，**`ge=2, le=16`** |
| `src/cmipget/downloader.py:417` | `_download_segmented`，Range 切分与分段抓取 |
| `src/cmipget/downloader.py:615` | 分段启用条件（`size_bytes >= max(segment_min_bytes, segment_count)`） |
| `src/cmipget/downloader.py:705` | 多镜像策略：按主机去重，最多 `min(segment_count, 4)` 个镜像并发探测 |
| `src/cmipget/downloader.py:959` | httpx 连接池：`max_connections = concurrency × segment_count + 4` |
| `src/cmipget/cli.py:414` / `:446` | CLI `--concurrency` / `--segments` |
| `src/cmipget/mcp/tools.py:372` | MCP 工具暴露的同名参数 |

### 硬约束与风险

- **`segment_count` 上限是 16**（pydantic `le=16`）。想测 24 段必须先改模型校验，或改用 `concurrency × segment_count` 组合。
- **改段数会破坏断点续传**：分片文件名是 `{dest}.part.{start}-{end}.seg`（`downloader.py:443`），Range 边界由 `segment_count` 决定。8→16 段后旧分片文件名与新 Range 全部不匹配，重启后不会续传，当前批次已下数据会作废并重新下载。续传逻辑本身是好的（`cur = seg_path.stat().st_size`、`Range: bytes={start+cur}-{end}`、`append=cur>0`），但**前提是段数不变**。
- 主任务 SIGTERM 只置 `stop_flag`，**跑完当前批次才退出**；改配置重启前要预留一个批次的等待时间。

### 建议的开发方向（按优先级）

1. **用 `httpx` 连接池复测**：复用单个 `AsyncClient`、合法 Range、≥60s 稳态窗口，重跑 8/12/16 段，拿到可与生产 1.4 MB/s 直接比较的绝对值。这是当前最缺的数据。
2. **自适应调段**：按 `HostHealthTracker` 记录的单连接速率动态决定 `segment_count`，而非全局固定值。
3. **跨镜像分段**：`try_urls` 已有最多 4 主机的逻辑，可评估把不同 Range 分散到不同节点，绕开单节点每连接限速。
4. **保守调优**：若第 1 步证实仍有余量，仅把 `segment_count` 8→12（不碰 16 上限、不碰 `concurrency`），观察 `FAILED` 率是否上升。

## 7. 复现脚本（第 3 轮）

在 Group 服务器的 `/data/incoming/CMIP6_Tos` 下执行；从 `manifests/file_manifest.json` 取一个 VERIFIED 大文件，用 `curl -k` 固定窗口测速。

```bash
python3 - <<'PY'
import json
fm = json.load(open('manifests/file_manifest.json'))
st = json.load(open('state/download_state.json'))
c = [e for e in fm if st.get(e['file_id'], {}).get('status') == 'VERIFIED'
     and 'ornl' in (e.get('primary_url') or '')
     and (e.get('size_bytes') or 0) > 3_000_000_000]
e = sorted(c, key=lambda x: -(x.get('size_bytes') or 0))[0]
json.dump({'url': e['primary_url'], 'size': int(e['size_bytes'])}, open('/tmp/_t.json', 'w'))
PY
python3 -u - <<'PY'
import subprocess, concurrent.futures, time, json
d = json.load(open('/tmp/_t.json'))
URL, W, CHUNK = d['url'], 20, 100 * 1024 * 1024

def seg(i):
    s, e = i * CHUNK, (i + 1) * CHUNK - 1
    p = subprocess.run(
        ['curl', '-k', '-sS', '-L', '--max-time', str(W), '--connect-timeout', '10',
         '-r', f'{s}-{e}', '-o', '/dev/null', '-w', '%{http_code} %{size_download} %{speed_download}', URL],
        capture_output=True, text=True)
    parts = p.stdout.strip().split()
    return (parts[0], int(parts[1])) if len(parts) >= 2 else ('ERR', 0)

for n in (1, 8, 16, 24):
    assert n * CHUNK < d['size'], 'Range would exceed file size (416)'
    t0 = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
        out = list(ex.map(seg, range(n)))
    wall = time.monotonic() - t0
    total = sum(x[1] for x in out)
    print(f'segs={n:2d} wall={wall:5.1f}s bytes={total/1e6:6.1f}MB '
          f'agg={total/wall/1e6:6.2f}MB/s', flush=True)
    time.sleep(1)
PY
```

**正式开发请改用 `httpx.AsyncClient`（复用连接池、合法 Range、certifi 校验）替换 `curl -k`，否则会重复第 5 节的局限。**

已提供 httpx 版复测脚本：`scripts/benchmark/bench_segments.py`（连接池复用、合法 Range、默认 60s 窗口）。用法：

```bash
.venv/bin/python scripts/benchmark/bench_segments.py "$URL" --segments 1,8,12,16 --window 60
```
