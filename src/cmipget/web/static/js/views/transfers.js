const selected = () => state.jobs?.find((j) => j.job_id === job);
const group = (j) =>
  !j || ["running", "paused", "queued"].includes(j.status)
    ? "queue"
    : j.status === "completed"
      ? "done"
      : "issues";

function formatSize(bytes) {
  if (bytes == null) return "—";
  const i = Math.max(0, Math.min(4, Math.floor(Math.log10(bytes || 1) / 3)));
  return Number((bytes / 1000 ** i).toFixed(2)) + " " + ["B", "KB", "MB", "GB", "TB"][i];
}
function appendUnbreakableYears(parent, text) {
  const re = /\b\d{4}\s*[–-]\s*\d{4}\b/g;
  let last = 0,
    match;
  while ((match = re.exec(text))) {
    if (match.index > last) parent.append(document.createTextNode(text.slice(last, match.index)));
    const years = document.createElement("span");
    years.className = "jobYears nowrap";
    years.textContent = match[0];
    parent.append(years);
    last = match.index + match[0].length;
  }
  if (last < text.length) parent.append(document.createTextNode(text.slice(last)));
}
function jobLabelNodes(label) {
  const wrap = document.createElement("span");
  wrap.className = "jobTitle";
  const raw = String(label || "");
  const parts = raw.split(/\s*·\s*/).filter(Boolean);
  if (parts.length <= 1) {
    appendUnbreakableYears(wrap, raw);
    return wrap;
  }
  let start = 0;
  if (/^CMIP\d+$/i.test(parts[0])) {
    const tag = document.createElement("span");
    tag.className = "jobProject";
    tag.textContent = parts[0];
    wrap.append(tag, document.createTextNode(" "));
    start = 1;
  }
  for (let i = start; i < parts.length; i++) {
    const part = parts[i];
    const seg = document.createElement("span");
    seg.className = part.length <= 24 && !/\s/.test(part) ? "jobSeg nowrap" : "jobSeg";
    appendUnbreakableYears(seg, part);
    if (i < parts.length - 1) {
      const sep = document.createElement("span");
      sep.className = "jobSep";
      sep.setAttribute("aria-hidden", "true");
      sep.textContent = "·";
      seg.append(sep);
    }
    wrap.append(seg);
    if (i < parts.length - 1) wrap.append(document.createTextNode(" "));
  }
  return wrap;
}
function jobBadge(j) {
  const names = {
    running: ["运行中", "Running"],
    queued: ["排队中", "Queued"],
    paused: ["已暂停", "Paused"],
    completed: ["已完成", "Completed"],
    failed: ["失败", "Failed"],
    cancelled: ["已取消", "Cancelled"],
    completed_with_errors: ["部分失败", "Partial errors"],
  };
  const waits = {
    disk: ["等待磁盘空间", "Waiting · disk"],
    restart: ["正在恢复", "Recovering"],
    retry: ["等待重试", "Waiting · retry"],
  };
  const label =
    j.waiting_for && j.status === "running"
      ? waits[j.waiting_for]
        ? tr(...waits[j.waiting_for])
        : tr(j.waiting_for, "Waiting · " + j.waiting_for)
      : names[j.status]
        ? tr(...names[j.status])
        : j.status.replaceAll("_", " ");
  const badge = document.createElement("span");
  badge.textContent = label;
  badge.className = "badge " + j.status;
  return badge;
}
function fraction(j) {
  if (j.status === "completed") return 1;
  return Math.min(
    1,
    j.size_known && j.total_bytes
      ? j.bytes_downloaded / j.total_bytes
      : j.completed_files / Math.max(1, j.total_files),
  );
}
function metrics(id, items) {
  el(id).replaceChildren(
    ...items.map(([label, value, target]) => {
      const card = node(target ? "button" : "article", label);
      card.append(node("b", value));
      if (target) card.onclick = () => show(target);
      return card;
    }),
  );
}
function controls(j) {
  const bar = node("nav", "");
  if (group(j) === "queue") {
    const paused = j.status === "paused";
    bar.append(
      button(paused ? "继续" : "暂停", () => control(j, paused ? "resume" : "pause")),
      button("取消", () => control(j, "cancel"), "warn"),
    );
  } else if (group(j) === "issues") {
    bar.append(button("重试", () => control(j, "retry"), "primary"));
  }
  return bar;
}
function jobRow(j) {
  const row = node("div", "");
  row.className = "jobRow";
  const label = j.dataset_label || j.current_file || j.job_id;
  const name = button("", () => select(j.job_id), "jobLink");
  name.title = label;
  const meta = document.createElement("small");
  meta.className = "jobMeta";
  const stamp = document.createElement("span");
  stamp.textContent = new Date(j.created_at).toLocaleString();
  const idTag = document.createElement("code");
  idTag.className = "jobId";
  idTag.textContent = j.job_id;
  meta.append(stamp, idTag);
  name.replaceChildren(jobLabelNodes(label), meta);

  const progress = node("div", "");
  progress.className = "jobProgress";
  const progressMeta = node("div", "");
  progressMeta.className = "jobProgressMeta";
  const ratio = fraction(j);
  const pct = document.createElement("strong");
  pct.className = "jobPct";
  pct.textContent = (ratio * 100).toFixed(1) + "%";
  const files = document.createElement("small");
  files.className = "jobFiles";
  files.textContent = j.completed_files + " / " + j.total_files + tr(" 个文件", " files");
  progressMeta.append(pct, files);
  const bar = node("progress", "");
  bar.className = "is-" + j.status;
  bar.max = 1;
  bar.value = ratio;
  bar.setAttribute("aria-label", j.job_id);
  progress.append(progressMeta, bar);

  const actions = controls(j);
  actions.prepend(button(tr("详情", "Details"), () => select(j.job_id), "jobDetailBtn"));
  row.append(name, jobBadge(j), progress, actions);
  if (group(j) === "issues") {
    row.classList.add("has-issue");
    const reason = document.createElement("div");
    reason.className = "reason";
    const text = document.createElement("span");
    text.textContent = j.error || tr("任务已取消，可重试。", "Cancelled. Retry to continue.");
    reason.append(text);
    row.append(reason);
  }
  return row;
}
function jobList(jobs) {
  const home = page === "home";
  const active = jobs.filter((j) => group(j) === "queue");
  const running = active.filter((j) => j.status === "running");
  if (home)
    metrics("metrics", [
      [tr("进行中", "Active"), state.totals?.active ?? active.length, "queue"],
      [
        tr("已完成任务", "Completed"),
        state.totals?.done ?? jobs.filter((j) => group(j) === "done").length,
        "done",
      ],
      [
        tr("异常与取消", "Issues & cancelled"),
        state.totals?.issues ?? jobs.filter((j) => group(j) === "issues").length,
        "issues",
      ],
      [
        tr("合计平均速度", "Combined job averages"),
        formatSize(state.totals?.rate ?? running.reduce((v, j) => v + j.session_bps, 0)) + "/s",
      ],
    ]);
  const shown = home ? jobs.slice(0, 5) : jobs.filter((j) => group(j) === page);
  el("listTitle").textContent = home
    ? tr("最近任务", "Recent jobs")
    : tr("下载任务", "Download jobs") + " · " + shown.length;
  el("bulk").hidden = page !== "queue" || !active.length;
  el("pauseAll").disabled = !active.some((j) => j.status !== "paused");
  el("resumeAll").disabled = !active.some((j) => j.status === "paused");
  const list = el("jobs");
  if (shown.length) {
    const head = document.createElement("div");
    head.className = "jobHead";
    head.setAttribute("aria-hidden", "true");
    const actionsHead = node("span", tr("操作", "Actions"));
    actionsHead.className = "jobHeadActions";
    head.append(
      node("span", tr("任务", "Job")),
      node("span", tr("状态", "Status")),
      node("span", tr("进度", "Progress")),
      actionsHead,
    );
    list.replaceChildren(head, ...shown.map(jobRow));
    return;
  }
  list.replaceChildren();
  if (home || page === "queue") {
    const start = node("div", "");
    start.className = "empty";
    start.append(
      node(
        "h2",
        home && !jobs.length
          ? tr("从第一个数据集开始", "Start with a dataset")
          : tr("暂无进行中的任务", "No active jobs"),
      ),
      node(
        "p",
        tr(
          "选择模式、试验与变量 → 核对文件和磁盘空间 → 启动下载",
          "Choose data → Review files and free space → Start downloading",
        ),
      ),
      button(tr("选择数据", "Choose data"), () => show("search"), "primary"),
    );
    list.append(start);
  } else
    list.append(
      node(
        "p",
        page === "done"
          ? tr("暂无已完成任务", "No completed jobs yet")
          : tr("没有失败或取消的任务", "No failed or cancelled jobs"),
      ),
    );
}
function openLibrary(id, j) {
  show(id);
  const list = el("dataset");
  const value =
    id === "report" && j.authorization.approved_id
      ? "plan:" + state.jobs.find((x) => x.authorization.approved_id === j.authorization.approved_id).job_id
      : j.output_dir === config.output
        ? ""
        : state.jobs.find((x) => x.output_dir === j.output_dir).job_id;
  list.value = value;
  libraryView();
}
function transfer(j) {
  el("back").textContent = tr("← 返回列表", "← Back to list");
  el("back").onclick = () => show(group(j));
  el("speed").hidden = !j;
  if (!j) {
    el("notice").textContent = tr("正在读取任务…", "Loading job…");
    return;
  }
  if (el("notice").textContent === tr("正在读取任务…", "Loading job…")) el("notice").textContent = "";
  for (const [id] of pages) {
    const link = el("nav-" + id);
    link.classList.toggle("active", id === group(j));
    link.setAttribute("aria-current", id === group(j) ? "page" : "false");
  }
  const live = j.status === "running" && !j.waiting_for;
  const left = j.total_bytes - j.bytes_downloaded;
  const eta =
    live && j.size_known && j.session_bps && left > 0 ? Math.ceil(left / j.session_bps / 60) + " min" : "—";
  metrics("progressMetrics", [
    [tr("已传输及复用", "Transferred & reused"), formatSize(j.bytes_downloaded)],
    [tr("完成文件", "Files done"), j.completed_files + " / " + j.total_files],
    [tr("本次平均速度", "Session average"), formatSize(j.session_bps) + "/s"],
    [tr("预计剩余时间", "Time remaining"), eta],
  ]);
  el("jobName").replaceChildren(jobLabelNodes(j.dataset_label || j.job_id), jobBadge(j));
  el("total").className = "is-" + j.status;
  el("total").max = 1;
  el("total").value = fraction(j);
  el("percent").textContent = (fraction(j) * 100).toFixed(1) + "%";
  el("destination").textContent =
    j.output_dir +
    " · " +
    (j.size_known && j.total_bytes ? formatSize(j.total_bytes) : tr("按文件数计算", "File-based progress")) +
    tr(" · 已复用 ", " · Reused ") +
    j.skipped_files +
    tr(" 个文件", " files");
  el("current").textContent =
    j.current_file && live ? tr("当前文件 · ", "Current file · ") + j.current_file : "";
  el("problem").textContent =
    j.waiting_for === "disk"
      ? tr("请释放下载目录的磁盘空间。", "Free space on the destination disk.")
      : j.error ||
        (j.status === "cancelled"
          ? tr("已取消。重试将复用可校验的断点。", "Cancelled. Retry to reuse valid partial files.")
          : "");
  el("controls").replaceChildren(...controls(j).children);
  el("followup").replaceChildren();
  if (group(j) !== "queue" && config) {
    el("followup").append(
      button(tr("本地校验", "Local data"), () => openLibrary("local", j), "primary"),
      button(tr("查看报告选项", "Report options"), () => openLibrary("report", j)),
    );
  }
  el("priority").hidden = group(j) !== "queue";
  if (group(j) === "queue" && !el("priority").contains(document.activeElement)) {
    const label = node("label", tr("优先级", "Priority"));
    const picker = node("select", "");
    for (const [value, zh] of [
      ["high", "高"],
      ["normal", "普通"],
      ["low", "低"],
    ])
      picker.add(new Option(tr(zh, value), value, false, value === j.priority));
    picker.onchange = () => control(j, picker.value);
    label.append(picker);
    el("priority").replaceChildren(label);
  }
  const bps = (state.data?.streams || []).reduce((n, s) => n + (s.bps || 0), 0);
  el("scope").textContent =
    tr("目录实时速度 ", "Directory live rate ") +
    formatSize(bps) +
    tr("/s · 最近 30 分钟 (MB/s)", "/s · Last 30 min (MB/s)");
  el("snapshot").disabled = !state.data;
  chart();
  details();
}
function draw() {
  directories();
  if (!el("queue").hidden) jobList(state.jobs || []);
  if (page === "transfer") transfer(selected());
}
