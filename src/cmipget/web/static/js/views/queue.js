function select(id) {
  job = id;
  filePage = 0;
  sessionStorage.setItem("selectedJob", id);
  offset = 0;
  events = [];
  audit = null;
  state = {};
  show("queue");
  el("notice").textContent = "";
  refresh();
}
async function control(j, action) {
  if (
    action === "cancel" &&
    !confirm(tr("取消任务并保留断点？", "Cancel and preserve partial files?") + " " + j.job_id)
  )
    return;
  try {
    el("notice").textContent = "";
    const r = await request("/control", { job: j.job_id, action, digest: j.authorization.plan_sha256 || "" });
    if (action === "audit") {
      if (job === j.job_id) {
        audit = r;
        details();
      }
      return;
    }
    if (action === "retry") select(r.job_id);
    else refresh();
  } catch (e) {
    el("notice").textContent = e.message;
  }
}
function chart() {
  const c = el("chart"),
    ctx = c.getContext("2d"),
    w = (c.width = c.clientWidth * 2),
    h = (c.height = 264);
  const rates = new Map(state.history || []),
    now = Math.floor(Date.now() / 10000) * 10;
  const max = Math.max(0.1, ...rates.values());
  ctx.font = "20px system-ui";
  ctx.fillStyle = "#567086";
  ctx.strokeStyle = "#e1e9ef";
  for (let i = 0; i <= 2; i++) {
    const y = 22 + i * 98;
    ctx.fillText(((max * (2 - i)) / 2).toFixed(2), 0, y + 5);
    ctx.beginPath();
    ctx.moveTo(92, y);
    ctx.lineTo(w, y);
    ctx.stroke();
  }
  ctx.strokeStyle = "#0764cf";
  ctx.lineWidth = 4;
  ctx.beginPath();
  for (let i = 0; i <= 180; i++) {
    const t = now - (180 - i) * 10;
    ctx.lineTo(92 + ((w - 92) * i) / 180, 218 - (196 * (rates.get(t) || 0)) / max);
  }
  ctx.stroke();
  ctx.fillText(when(now - 1800), 92, 254);
  ctx.fillText(when(now), w - 126, 254);
}
function details() {
  const d = state.data || {},
    files = d.files || [],
    j = (state.jobs || []).find((x) => x.job_id === job);
  const liveRate = (d.streams || []).reduce((n,s) => n + (s.bps || 0),0);
  el("detail").textContent = [
    j && tr("实时 ", "Live ") + mb(liveRate) + " MB/s",
    j?.output_dir,
    j && tr("平均 ", "Average ") + mb(j.session_bps) + " MB/s",
    j?.restarts > 0 && tr("自动重启 ", "Restarts ") + j.restarts,
    j?.runtime.concurrency && tr("并发 ", "Concurrency ") + j.runtime.concurrency,
    Number(j?.runtime.rate_limit_kib) > 0 && j.runtime.rate_limit_kib + " KiB/s",
    j?.waiting_for === "disk" && tr("等待磁盘空间", "Waiting for disk space"),
    j?.runtime.keep_awake && tr("防休眠 ", "Sleep inhibitor ") + j.runtime.keep_awake,
    j?.status === "running" && j.session_bps > 0 && j.total_bytes > j.bytes_downloaded &&
      "ETA " + Math.ceil((j.total_bytes - j.bytes_downloaded) / j.session_bps / 60) + " min",
    ...Object.entries(d.errors || {}).map(([name, count]) => name + " × " + count),
    j?.error,
  ]
    .filter(Boolean)
    .join(" · ");
  el("tabs").replaceChildren(
    ...["文件", "镜像", "分段", "审计", "事件"].map((name) =>
      button(
        name,
        () => {
          tab = name;
          details();
        },
        tab === name ? "active" : "",
      ),
    ),
  );
  if (tab === "文件") {
    const count = 100, pages = Math.ceil(files.length / count);
    filePage = Math.min(filePage, Math.max(0, pages - 1));
    if (pages > 1) {
      const prev = button(tr("上一页", "Previous"), () => { filePage--; details(); });
      const next = button(tr("下一页", "Next"), () => { filePage++; details(); });
      prev.disabled = filePage === 0;
      next.disabled = filePage >= pages - 1;
      el("tabs").append(prev, node("span", (filePage + 1) + " / " + pages), next);
    }
    table(
      "content",
      ["文件", "状态", "主机", "已接收 MB", "复用 MB", "错误", "重试时间"],
      files.slice(filePage * count, (filePage + 1) * count).map((f) => [
        f.filename,
        f.state,
        f.host,
        mb(f.received + f.active),
        mb(f.reused),
        f.error,
        f.retry ? when(f.retry) : null,
      ]),
    );
  }
  if (tab === "分段") {
    table("content", ["文件", "主机", "分片范围", "已接收 MB", "进度比例", "MB/s"],
      (d.streams || []).map((s) => {
        const m = /^bytes=(\d+)-(\d+)$/.exec(s.span);
        const pct = m ? (100 * s.bytes / (Number(m[2]) - Number(m[1]) + 1)).toFixed(1) + "%" : "—";
        return [s.filename, s.host, s.span, mb(s.bytes || 0), pct, mb(s.bps || 0)];
      }));
  }
  if (tab === "镜像") {
    const hosts = new Map();
    for (const f of files) if (f.host) hosts.set(f.host, (hosts.get(f.host) || 0) + 1);
    const streams = d.streams || [];
    for (const s of streams) if (!hosts.has(s.host)) hosts.set(s.host, 0);
    table(
      "content",
      ["主机", "已记录文件", "活跃连接", "MB/s", "健康状态", "分片范围"],
      Array.from(hosts, ([k, n]) => {
        const live = streams.filter((s) => s.host === k);
        const health = d.hosts?.find((h) => h.host === k);
        return [k, n, live.length, mb(live.reduce((sum, s) => sum + (s.bps || 0), 0)), health?.status, live.map((s) => s.span).join(", ")];
      }),
    );
  }
  if (tab === "事件")
    table(
      "content",
      ["时间", "事件", "文件", "说明"],
      [...events]
        .reverse()
        .map((e) => [when(e.ts), e.event, e.filename, e.reason || e.error_type || e.selected || e.host]),
    );
  if (tab === "审计") {
    if (j) el("tabs").append(button("检查 NetCDF", () => control(j, "audit")));
    if (!audit) el("content").replaceChildren(node("p", j ? "手动检查目录中的科学数据。" : "请先选择任务。"));
    else {
      table(
        "content",
        ["文件", "模式", "成员", "网格", "日历", "检查结果"],
        audit.files.map((f) => [
          f.filename,
          f.model,
          f.member,
          f.grid,
          f.calendar,
          f.issues.join(", ") || "OK",
        ]),
      );
      el("content").prepend(
        node(
          "p",
          audit.detail ||
            audit.status +
              tr(" · 缺少试验 ", " · Missing experiments ") +
              JSON.stringify(audit.missing_experiments),
        ),
      );
    }
  }
}
function draw() {
  const jobs = state.jobs || [],
    active = jobs.filter((j) => j.status === "running");
  const metrics = [
    ["运行中", active.length],
    ["已暂停", jobs.filter((j) => j.status === "paused").length],
    ["已完成任务", jobs.filter((j) => j.status === "completed").length],
    [tr("任务平均速率之和", "Sum of job averages"), mb(active.reduce((n, j) => n + j.session_bps, 0)) + " MB/s"],
  ];
  el("metrics").replaceChildren(
    ...metrics.map(([k, v]) => {
      const a = node("article", k);
      a.append(node("b", v));
      return a;
    }),
  );
  if (!el("jobs").contains(document.activeElement) || document.activeElement.tagName !== "SELECT") {
    table(
      "jobs",
      ["任务", "状态", "完成文件", "进度", "优先级", "操作"],
      jobs.map((j) => {
        const p = node("progress", "");
        p.max = Math.max(1, j.total_bytes || j.total_files);
        p.value = j.total_bytes ? j.bytes_downloaded : j.completed_files;
        const controls = node("span", ""),
          priority = node("select", "");
        priority.setAttribute("aria-label", "优先级 " + j.job_id);
        for (const [val, label] of [
          ["high", "高"],
          ["normal", "普通"],
          ["low", "低"],
        ])
          priority.add(new Option(english ? val : label, val, false, val === j.priority));
        priority.onchange = () => control(j, priority.value);
        priority.disabled = !["queued", "running", "paused"].includes(j.status);
        if (!priority.disabled)
          controls.append(
            button(j.status === "paused" ? "继续" : "暂停", () =>
              control(j, j.status === "paused" ? "resume" : "pause"),
            ),
            button("取消", () => control(j, "cancel"), "warn"),
          );
        if (["cancelled", "failed", "completed_with_errors"].includes(j.status))
          controls.append(button("重试", () => control(j, "retry")));
        const statusNames = {
          completed: "已完成",
          running: "运行中",
          queued: "排队中",
          paused: "已暂停",
          failed: "失败",
          cancelled: "已取消",
          completed_with_errors: "部分失败",
        };
        const badge = node("span", j.waiting_for ? tr(({disk:"等待磁盘空间",restart:"正在恢复",retry:"等待重试"})[j.waiting_for], j.waiting_for) : tr(statusNames[j.status] || j.status, j.status.replaceAll("_", " ")));
        badge.className = "badge " + j.status;
        if (priority.disabled && !controls.childElementCount)
          controls.append(button(tr("查看详情", "Details"), () => select(j.job_id)));
        return [
          button(j.job_id, () => select(j.job_id), job === j.job_id ? "active" : ""),
          badge,
          j.completed_files + " / " + j.total_files,
          p,
          priority,
          controls,
        ];
      }),
    );
  }
  directories();
  el("snapshot").disabled = !state.data;
  if (page === "queue") { chart(); details(); }
}
async function refresh() {
  if (busy) return;
  busy = true;
  const id = job;
  try {
    const data = await request("/state?job=" + encodeURIComponent(job) + "&offset=" + offset);
    if (job !== id) return;
    if (!job && data.jobs.length) {
      job = data.jobs.find((j) => j.job_id === sessionStorage.getItem("selectedJob"))?.job_id || data.jobs[0].job_id;
      return;
    }
    state = data;
    events = events.concat(data.events).slice(-1000);
    offset = data.offset;
    draw();
    el("status").textContent = tr("● 已连接", "● Connected");
  } catch (e) {
    el("status").textContent = e.message + tr(" · 正在重连", " · Reconnecting");
  } finally {
    busy = false;
    if (job !== id) refresh();
  }
}
