const selected = () => state.jobs?.find((j) => j.job_id === job);
const group = (j) => (!j || ["running", "paused", "queued"].includes(j.status) ? "queue" : j.status === "completed" ? "done" : "issues");
const badgeNames = {
  running: ["运行中", "Running"], queued: ["排队中", "Queued"], paused: ["已暂停", "Paused"], completed: ["已完成", "Completed"],
  failed: ["失败", "Failed"], cancelled: ["已取消", "Cancelled"], completed_with_errors: ["部分失败", "Partial errors"],
};
const waitNames = { disk: ["等待磁盘空间", "Waiting · disk"], restart: ["正在恢复", "Recovering"], retry: ["等待重试", "Waiting · retry"] };

function appendUnbreakableYears(parent, text) {
  const re = /\b\d{4}\s*[–-]\s*\d{4}\b/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) parent.append(text.slice(last, m.index));
    parent.append(node("span", m[0], "jobYears nowrap")); last = m.index + m[0].length;
  }
  if (last < text.length) parent.append(text.slice(last));
}
function jobLabelNodes(label) {
  const wrap = mk("span", "jobTitle"), raw = String(label || ""), parts = raw.split(/\s*·\s*/).filter(Boolean);
  if (parts.length <= 1) { appendUnbreakableYears(wrap, raw); return wrap; }
  let start = 0;
  if (/^CMIP\d+$/i.test(parts[0])) { wrap.append(node("span", parts[0], "jobProject"), " "); start = 1; }
  for (let i = start; i < parts.length; i++) {
    const part = parts[i], seg = mk("span", part.length <= 24 && !/\s/.test(part) ? "jobSeg nowrap" : "jobSeg");
    appendUnbreakableYears(seg, part);
    if (i < parts.length - 1) { const sep = node("span", "·", "jobSep"); sep.setAttribute("aria-hidden", "true"); seg.append(sep); }
    wrap.append(seg); if (i < parts.length - 1) wrap.append(" ");
  }
  return wrap;
}
function jobBadge(j) {
  const label = j.waiting_for && j.status === "running"
    ? (waitNames[j.waiting_for] ? tr(...waitNames[j.waiting_for]) : tr(j.waiting_for, "Waiting · " + j.waiting_for))
    : (badgeNames[j.status] ? tr(...badgeNames[j.status]) : j.status.replaceAll("_", " "));
  return node("span", label, "badge " + j.status);
}
const fraction = (j) => j.status === "completed" ? 1 : Math.min(1, j.size_known && j.total_bytes ? j.bytes_downloaded / j.total_bytes : j.completed_files / Math.max(1, j.total_files));
const metrics = (id, items) => el(id).replaceChildren(...items.map(([label, value, target]) => {
  const card = node(target ? "button" : "article", label); card.append(node("b", value));
  if (target) card.onclick = () => show(target);
  return card;
}));
function controls(j) {
  const bar = mk("nav", "");
  if (group(j) === "queue") {
    const paused = j.status === "paused";
    bar.append(button(paused ? "继续" : "暂停", () => control(j, paused ? "resume" : "pause")), button("取消", () => control(j, "cancel"), "warn"));
  } else if (group(j) === "issues") bar.append(button("重试", () => control(j, "retry"), "primary"));
  return bar;
}
function jobRow(j) {
  const label = j.dataset_label || j.current_file || j.job_id, ratio = fraction(j);
  const name = Object.assign(button("", () => select(j.job_id), "jobLink"), { title: label });
  name.replaceChildren(jobLabelNodes(label), mk("small", "jobMeta", node("span", new Date(j.created_at).toLocaleString()), node("code", j.job_id, "jobId")));
  const bar = Object.assign(node("progress", "", "is-" + j.status), { max: 1, value: ratio }); bar.setAttribute("aria-label", j.job_id);
  const progress = mk("div", "jobProgress", mk("div", "jobProgressMeta", node("strong", (ratio * 100).toFixed(1) + "%", "jobPct"),
    node("small", j.completed_files + " / " + j.total_files + tr(" 个文件", " files"), "jobFiles")), bar);
  const actions = controls(j); actions.prepend(button(tr("详情", "Details"), () => select(j.job_id), "jobDetailBtn"));
  const row = mk("div", "jobRow", name, jobBadge(j), progress, actions);
  if (group(j) === "issues") {
    row.classList.add("has-issue");
    row.append(mk("div", "reason", node("span", j.error || tr("已取消", "Cancelled"))));
  }
  return row;
}
function jobList(jobs) {
  const home = page === "home", active = jobs.filter((j) => group(j) === "queue"), running = active.filter((j) => j.status === "running");
  if (home) metrics("metrics", [
    [tr("进行中", "Active"), state.totals?.active ?? active.length, "queue"],
    [tr("已完成任务", "Completed"), state.totals?.done ?? jobs.filter((j) => group(j) === "done").length, "done"],
    [tr("异常与取消", "Issues & cancelled"), state.totals?.issues ?? jobs.filter((j) => group(j) === "issues").length, "issues"],
    [tr("总平均速度", "Total average speed"), formatSize(state.totals?.rate ?? running.reduce((v, j) => v + j.session_bps, 0)) + "/s"],
  ]);
  const shown = home ? jobs.slice(0, 5) : jobs.filter((j) => group(j) === page), list = el("jobs");
  el("listTitle").textContent = home ? tr("最近任务", "Recent jobs") : tr("下载任务", "Download jobs") + " · " + shown.length;
  el("bulk").hidden = page !== "queue" || !active.length;
  el("pauseAll").disabled = !active.some((j) => j.status !== "paused"); el("resumeAll").disabled = !active.some((j) => j.status === "paused");
  if (shown.length) {
    const head = mk("div", "jobHead", node("span", tr("任务", "Job")), node("span", tr("状态", "Status")),
      node("span", tr("进度", "Progress")), node("span", tr("操作", "Actions"), "jobHeadActions"));
    head.setAttribute("aria-hidden", "true"); return list.replaceChildren(head, ...shown.map(jobRow));
  }
  if (home || page === "queue") return list.replaceChildren(mk("div", "empty",
    node("h2", home && !jobs.length ? tr("从第一个数据集开始", "Start with a dataset") : tr("暂无进行中的任务", "No active jobs")),
    node("p", tr("选择数据 → 核对空间 → 启动下载", "Choose data → Review space → Download")),
    button(tr("选择数据", "Choose data"), () => show("search"), "primary")));
  list.replaceChildren(node("p", page === "done" ? tr("暂无已完成任务", "No completed jobs yet") : tr("没有失败或取消的任务", "No failed or cancelled jobs")));
}
function openLibrary(id, j) {
  show(id);
  const jobs = state.jobs || [];
  const planMatch = j.authorization.approved_id
    ? jobs.find((x) => x.authorization.approved_id === j.authorization.approved_id)
    : null;
  const dirMatch = jobs.find((x) => x.output_dir === j.output_dir);
  el("dataset").value = id === "report" && planMatch
    ? "plan:" + planMatch.job_id
    : j.output_dir === config?.output ? "" : (dirMatch?.job_id || "");
  libraryView();
}
function transfer(j) {
  el("back").textContent = tr("← 返回列表", "← Back to list"); el("back").onclick = () => show(group(j)); el("speed").hidden = !j;
  const loading = tr("正在读取任务…", "Loading job…");
  if (!j) { el("notice").textContent = loading; return; }
  if (el("notice").textContent === loading) el("notice").textContent = "";
  setNavActive(group(j), false);
  const live = j.status === "running" && !j.waiting_for, left = j.total_bytes - j.bytes_downloaded;
  const mins = live && j.size_known && j.session_bps && left > 0 ? Math.ceil(left / j.session_bps / 60) : 0;
  const eta = mins ? (mins >= 60 ? Math.floor(mins / 60) + tr(" 小时 ", "h ") + (mins % 60) + tr(" 分钟", "m") : mins + tr(" 分钟", " min")) : "—";
  metrics("progressMetrics", [
    [tr("已下载（含复用）", "Downloaded (incl. reused)"), formatSize(j.bytes_downloaded)],
    [tr("已完成文件", "Files done"), j.completed_files + " / " + j.total_files],
    [tr("本次平均速度", "Session average"), formatSize(j.session_bps) + "/s"],
    [tr("预计剩余", "Time remaining"), eta],
  ]);
  el("jobName").replaceChildren(jobLabelNodes(j.dataset_label || j.job_id), jobBadge(j));
  Object.assign(el("total"), { className: "is-" + j.status, max: 1, value: fraction(j) });
  el("percent").textContent = (fraction(j) * 100).toFixed(1) + "%";
  el("destination").textContent = j.output_dir + " · " +
    (j.size_known && j.total_bytes ? formatSize(j.total_bytes) : tr("按文件数计算", "File-based")) +
    (j.skipped_files ? tr(" · 复用 ", " · Reused ") + j.skipped_files : "");
  if (Number(j.runtime?.request_failures) || Number(j.runtime?.retry_waits)) {
    el("destination").textContent += tr(" · 失败 ", " · Failures ") +
      j.runtime.request_failures + tr(" · 重试 ", " · Retries ") + j.runtime.retry_waits;
  }
  el("current").textContent = j.current_file && live ? j.current_file : "";
  el("problem").textContent = j.waiting_for === "disk" ? tr("磁盘空间不足。", "Low disk space.")
    : j.error || (j.status === "cancelled" ? tr("已取消（重试将续传）", "Cancelled (retry resumes)") : "");
  el("controls").replaceChildren(...controls(j).children);
  el("followup").replaceChildren(...(group(j) !== "queue" && config ? [
    button(tr("本地校验", "Local data"), () => openLibrary("local", j), "primary"),
    button(tr("生成报告", "Reports"), () => openLibrary("report", j)),
  ] : []));
  el("priority").hidden = group(j) !== "queue";
  if (group(j) === "queue" && !el("priority").contains(document.activeElement)) {
    const picker = node("select", "");
    for (const [val, zh, en] of [["high", "高", "High"], ["normal", "普通", "Normal"], ["low", "低", "Low"]]) picker.add(new Option(tr(zh, en), val, false, val === j.priority));
    picker.onchange = () => control(j, picker.value);
    el("priority").replaceChildren(mk("label", "", tr("优先级", "Priority"), picker));
  }
  const bps = (state.data?.streams || []).reduce((n, s) => n + (s.bps || 0), 0);
  el("scope").textContent = tr("实时 ", "Live ") + formatSize(bps) + tr("/s · 近 30 分钟", "/s · 30m");
  el("snapshot").disabled = !state.data; chart(); details();
}
function draw() { directories(); if (!el("queue").hidden) jobList(state.jobs || []); if (page === "transfer") transfer(selected()); }
