const fileStateZh = {
  VERIFIED: "校验通过", COMPLETE: "已完成", DOWNLOADING: "下载中", VERIFYING: "校验中",
  RETRY_WAIT: "等待重试", PENDING: "等待中", PAUSED: "已暂停", QUEUED: "排队中",
  FAILED: "失败", BLOCKED: "已阻塞", CORRUPT: "校验失败", INTERRUPTED: "已中断",
  REFRESHING: "正在刷新", CHECK_PENDING: "待可读性检查",
};
const inflight = new Set();
function select(id) {
  job = id; filePage = 0; offset = 0; events = []; audit = null; state = { jobs: state.jobs }; tab = "文件";
  if (!el("advanced").hidden) toggleAdvanced(false);
  show("transfer"); refresh();
}
async function control(j, action) {
  const opKey = j.job_id + ":" + action;
  if (inflight.has(opKey)) return;
  if (action === "cancel" && !confirm(tr("取消任务并保留断点？", "Cancel and preserve partial files?") + " " + j.job_id)) return;
  inflight.add(opKey);
  try {
    el("notice").textContent = "";
    const r = await request("/control", { job: j.job_id, action, digest: j.authorization.plan_sha256 || "" });
    if (action === "audit") { if (job === j.job_id) { audit = r; details(); } return; }
    if (action === "retry") select(r.job_id); else refresh();
  } catch (e) { el("notice").textContent = e.message; }
  finally { inflight.delete(opKey); }
}
function toggleAdvanced(reload = true) {
  const hide = !el("advanced").hidden;
  el("advanced").hidden = hide; el("more").setAttribute("aria-expanded", String(!hide));
  el("more").textContent = hide ? tr("高级详情", "Advanced details") : tr("收起详情", "Hide details");
  tab = "文件"; details(); if (reload) refresh();
}
el("more").onclick = () => toggleAdvanced();

function chart(now = Math.floor((state.server_time ? state.server_time * 1000 : Date.now()) / 10000) * 10) {
  const c = el("chart"), ctx = c.getContext("2d");
  const w = (c.width = Math.max(320, c.clientWidth * 2)), h = (c.height = 280), left = 88, right = w - 12, top = 24, bottom = 228;
  const rates = new Map(state.history || []), max = Math.max(0.1, ...rates.values());
  ctx.clearRect(0, 0, w, h);
  Object.assign(ctx, { font: "20px -apple-system, BlinkMacSystemFont, system-ui, sans-serif", fillStyle: "#64748b", strokeStyle: "rgba(148, 163, 184, 0.24)", lineWidth: 2, textAlign: "left" });
  for (let i = 0; i <= 2; i++) {
    const y = top + (i * (bottom - top)) / 2;
    ctx.fillText(((max * (2 - i)) / 2).toFixed(2), 0, y + 6);
    ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right, y); ctx.stroke();
  }
  const points = Array.from({ length: 181 }, (_, i) => [left + ((right - left) * i) / 180, bottom - ((bottom - top) * (rates.get(now - (180 - i) * 10) || 0)) / max]);
  const grad = ctx.createLinearGradient(0, top, 0, bottom);
  grad.addColorStop(0, "rgba(56, 189, 248, 0.24)"); grad.addColorStop(0.65, "rgba(37, 99, 235, 0.07)"); grad.addColorStop(1, "rgba(37, 99, 235, 0.0)");
  ctx.fillStyle = grad; ctx.beginPath(); ctx.moveTo(left, bottom);
  points.forEach(([x, y]) => ctx.lineTo(x, y)); ctx.lineTo(right, bottom); ctx.closePath(); ctx.fill();
  const lineGrad = ctx.createLinearGradient(left, 0, right, 0);
  lineGrad.addColorStop(0, "#2563eb"); lineGrad.addColorStop(1, "#38bdf8");
  Object.assign(ctx, { strokeStyle: lineGrad, lineWidth: 3.5, lineJoin: "round", lineCap: "round" });
  ctx.beginPath(); points.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y))); ctx.stroke();
  ctx.fillStyle = "#64748b"; ctx.textAlign = "left"; ctx.fillText(when(now - 1800), left, 266);
  ctx.textAlign = "right"; ctx.fillText(when(now), right, 266);
}
function details() {
  const d = state.data || {}, files = d.files || [], streams = d.streams || [], j = (state.jobs || []).find((x) => x.job_id === job);
  const liveRate = streams.reduce((n, s) => n + (s.bps || 0), 0), simple = el("advanced").hidden;
  el("detail").textContent = [
    j && tr("目录实时 ", "Directory live ") + mb(liveRate) + " MB/s", j?.output_dir,
    j && tr("平均 ", "Average ") + mb(j.session_bps) + " MB/s", j?.restarts > 0 && tr("自动重启 ", "Restarts ") + j.restarts,
    j?.runtime.concurrency && tr("并发 ", "Concurrency ") + j.runtime.concurrency,
    Number(j?.runtime.rate_limit_kib) > 0 && j.runtime.rate_limit_kib + " KiB/s",
    j?.waiting_for === "disk" && tr("等待磁盘空间", "Waiting for disk space"),
    j?.runtime.keep_awake && tr("防休眠 ", "Sleep inhibitor ") + j.runtime.keep_awake,
    ...Object.entries(d.errors || {}).map(([name, count]) => name + " × " + count), j?.error,
  ].filter(Boolean).join(" · ");
  el("tabs").replaceChildren(...(simple ? [] : ["文件", "镜像", "分段", "审计", "事件"]).map((name) =>
    button(name, () => { tab = name; details(); }, tab === name ? "active" : "")));
  if (tab === "文件") {
    const pages = Math.ceil((d.file_count ?? files.length) / 100);
    filePage = Math.min(filePage, Math.max(0, pages - 1));
    if (pages > 1) {
      const prev = Object.assign(button(tr("上一页", "Previous"), () => { filePage--; refresh(); }), { disabled: filePage === 0 });
      const next = Object.assign(button(tr("下一页", "Next"), () => { filePage++; refresh(); }), { disabled: filePage >= pages - 1 });
      el("tabs").append(prev, node("span", filePage + 1 + " / " + pages), next);
    }
    return simple
      ? table("content", ["文件", "状态", tr("文件大小", "Size"), "已接收 MB", "错误"], files.map((f) => [
          f.filename, tr(fileStateZh[f.state] || f.state, f.state.toLowerCase().replaceAll("_", " ")),
          f.size == null ? "—" : mb(f.size) + " MB", mb(f.received + f.active), f.error]))
      : table("content", ["文件", "状态", "主机", "已接收 MB", "复用 MB", "错误", "重试时间"], files.map((f) => [
          f.filename, f.state, f.host, mb(f.received + f.active), mb(f.reused), f.error, f.retry ? when(f.retry) : null]));
  }
  if (tab === "分段") {
    table("content", ["文件", "主机", "分片范围", "已接收 MB", "进度比例", "MB/s"], streams.map((s) => {
      const m = /^bytes=(\d+)-(\d+)$/.exec(s.span);
      const pct = m ? ((100 * s.bytes) / (Number(m[2]) - Number(m[1]) + 1)).toFixed(1) + "%" : "—";
      return [s.filename, s.host, s.span, mb(s.bytes || 0), pct, mb(s.bps || 0)];
    }));
  } else if (tab === "镜像") {
    const hosts = new Map(Object.entries(d.host_counts || {}));
    for (const s of streams) if (!hosts.has(s.host)) hosts.set(s.host, 0);
    table("content", ["主机", "已记录文件", "活跃连接", "MB/s", "健康状态", "分片范围"], Array.from(hosts, ([k, n]) => {
      const live = streams.filter((s) => s.host === k);
      return [k, n, live.length, mb(live.reduce((sum, s) => sum + (s.bps || 0), 0)),
        d.hosts?.find((h) => h.host === k)?.status, live.map((s) => s.span).join(", ")];
    }));
  } else if (tab === "事件") {
    table("content", ["时间", "事件", "文件", "说明"],
      [...events].reverse().map((e) => [when(e.ts), e.event, e.filename, e.reason || e.error_type || e.selected || e.host]));
  } else if (tab === "审计") {
    if (j) el("tabs").append(button("检查 NetCDF", () => control(j, "audit")));
    if (!audit) return el("content").replaceChildren(node("p", j ? tr("点击上方按钮检查 NetCDF。", "Click above to check NetCDF.") : tr("请先选择任务。", "Select a job first.")));
    table("content", ["文件", "模式", "成员", "网格", "日历", "检查结果"],
      audit.files.map((f) => [f.filename, f.model, f.member, f.grid, f.calendar, f.issues.join(", ") || "OK"]));
    el("content").prepend(node("p", audit.detail || audit.status + tr(" · 缺少试验 ", " · Missing experiments ") + JSON.stringify(audit.missing_experiments)));
  }
}
async function refresh() {
  if (busy) return;
  busy = true;
  const id = job, requestedPage = filePage, home = page === "home", summary = page !== "transfer", advanced = !el("advanced").hidden;
  const stale = () => home !== (page === "home") || job !== id || requestedPage !== filePage || summary !== (page !== "transfer") || advanced !== !el("advanced").hidden;
  try {
    const qs = new URLSearchParams({
      job: summary ? "" : job, home: Number(home), summary: Number(summary),
      advanced: Number(advanced), offset, page: requestedPage, revision: state.revision || "",
    });
    const data = await request("/state?" + qs);
    if (stale()) return;
    if (data.unchanged) {
      if (Number.isFinite(data.server_time)) state.server_time = data.server_time;
      el("status").textContent = tr("● 已连接", "● Connected");
      return;
    }
    state = data;
    if (Array.isArray(data.events)) events = events.concat(data.events).slice(-1000);
    if (Number.isInteger(data.offset) && data.offset >= 0) offset = data.offset;
    draw(); el("status").textContent = tr("● 已连接", "● Connected");
  } catch (e) {
    el("status").textContent = e.status === 403 ? e.message : e.message + tr(" · 正在重连", " · Reconnecting");
  }
  finally { busy = false; if (stale()) refresh(); }
}
