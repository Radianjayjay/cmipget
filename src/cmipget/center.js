"use strict";
const el = (id) => document.getElementById(id);
const key = location.hash.slice(1) || sessionStorage.getItem("cmipget");
if (location.hash) {
  if (key !== sessionStorage.getItem("cmipget")) sessionStorage.removeItem("plan_id");
  sessionStorage.setItem("cmipget", key);
  history.replaceState(null, "", location.pathname);
}
let job = "",
  offset = 0,
  events = [],
  tab = "文件",
  state = {},
  audit = null,
  busy = false;
const english = sessionStorage.getItem("lang") === "en";
const tr = (zh, en) => (english ? en : zh);
const words = {
  文件: "Files",
  状态: "Status",
  主机: "Host",
  "已接收 MB": "Received MB",
  "复用 MB": "Reused MB",
  错误: "Error",
  重试时间: "Retry",
  镜像: "Mirrors",
  审计: "Audit",
  事件: "Events",
  已记录文件: "Files",
  活跃连接: "Streams",
  分片范围: "Ranges",
  时间: "Time",
  说明: "Details",
  "检查 NetCDF": "Check NetCDF",
  模式: "Model",
  成员: "Member",
  网格: "Grid",
  日历: "Calendar",
  检查结果: "Findings",
  运行中: "Running",
  已暂停: "Paused",
  已完成任务: "Completed jobs",
  总下载速率: "Combined rate",
  任务: "Job",
  完成文件: "Files",
  进度: "Progress",
  优先级: "Priority",
  操作: "Actions",
  继续: "Resume",
  暂停: "Pause",
  取消: "Cancel",
  重试: "Retry",
  暂无记录: "No records",
  "手动检查目录中的科学数据。": "Run a scientific check on this directory.",
  "请先选择任务。": "Select a job first.",
};
const translate = (v) => (english && Object.hasOwn(words, v) ? words[v] : v);
const node = (tag, value) => {
  const x = document.createElement(tag);
  x.textContent = translate(value) ?? "—";
  return x;
};
const button = (label, fn, style = "") => {
  const b = node("button", label);
  b.className = style;
  b.onclick = fn;
  return b;
};
const mb = (n) => (n / 1e6).toFixed(2);
const when = (t) => new Date(t * 1000).toLocaleTimeString();
function table(id, fields, rows) {
  const wrap = el(id),
    t = node("table", ""),
    h = t.createTHead().insertRow(),
    body = t.createTBody();
  fields.forEach((f) => h.append(node("th", f)));
  for (const row of rows) {
    const tr = body.insertRow();
    for (const val of row) {
      const c = tr.insertCell();
      if (val instanceof Node) c.append(val);
      else c.textContent = c.title = val ?? "—";
    }
  }
  const pos = [wrap.scrollLeft, wrap.scrollTop];
  wrap.replaceChildren(rows.length ? t : node("p", "暂无记录"));
  wrap.scrollTo(...pos);
}
async function request(url, payload) {
  const r = await fetch(url, {
    method: payload ? "POST" : "GET",
    headers: { "X-Cmipget-Key": key || "", "Content-Type": "application/json" },
    body: payload ? JSON.stringify(payload) : undefined,
  });
  if (r.status === 403)
    throw Error(
      tr("授权失效，请重新打开终端打印的完整链接", "Reopen the full terminal link to authenticate"),
    );
  const d = await r.json();
  if (!r.ok) throw Error(d.error || r.status);
  return d;
}
function select(id) {
  job = id;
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
  el("detail").textContent = [
    j?.output_dir,
    j?.runtime.version,
    j?.runtime.keep_awake && tr("防休眠 ", "Sleep inhibitor ") + j.runtime.keep_awake,
    d.eta_seconds && "ETA " + Math.ceil(d.eta_seconds / 60) + " min",
    j?.error,
  ]
    .filter(Boolean)
    .join(" · ");
  el("tabs").replaceChildren(
    ...["文件", "镜像", "审计", "事件"].map((name) =>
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
  if (tab === "文件")
    table(
      "content",
      ["文件", "状态", "主机", "已接收 MB", "复用 MB", "错误", "重试时间"],
      files.map((f) => [
        f.filename,
        f.state,
        f.host,
        mb(f.received + f.active),
        mb(f.reused),
        f.error,
        f.retry ? when(f.retry) : null,
      ]),
    );
  if (tab === "镜像") {
    const hosts = new Map();
    for (const f of files) if (f.host) hosts.set(f.host, (hosts.get(f.host) || 0) + 1);
    const streams = d.streams || [];
    for (const s of streams) if (!hosts.has(s.host)) hosts.set(s.host, 0);
    table(
      "content",
      ["主机", "已记录文件", "活跃连接", "分片范围"],
      Array.from(hosts, ([k, n]) => {
        const live = streams.filter((s) => s.host === k);
        return [k, n, live.length, live.map((s) => s.span).join(", ")];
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
    ["总下载速率", mb(active.reduce((n, j) => n + j.session_bps, 0)) + " MB/s"],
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
        const badge = node("span", tr(statusNames[j.status] || j.status, j.status.replaceAll("_", " ")));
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
  chart();
  details();
}
async function refresh() {
  if (busy) return;
  busy = true;
  const id = job;
  try {
    const data = await request("/state?job=" + encodeURIComponent(job) + "&offset=" + offset);
    if (job !== id) return;
    if (!job && data.jobs.length) {
      job = data.jobs[0].job_id;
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

const pages = [
  ["home", "首页概览", "Overview"],
  ["search", "数据检索", "Search"],
  ["plan", "下载计划", "Plan"],
  ["queue", "下载中心", "Transfers"],
  ["local", "本地数据", "Local data"],
  ["science", "科学审计", "Audit"],
  ["report", "科研报告", "Reports"],
  ["settings", "系统设置", "Settings"],
];
let page = "home",
  config,
  reviewing = null,
  working = false,
  view = 0;
const workspace = (action, fields = {}) => request("/workspace", { action, ...fields });
async function task(fn) {
  if (working) return;
  working = true;
  el("notice").textContent = "";
  el("pending").textContent = tr("处理中，请稍候…", "Working…");
  try {
    await fn();
  } catch (e) {
    el("notice").textContent = e.message;
  } finally {
    working = false;
    el("pending").textContent = "";
  }
}
function show(id) {
  page = id;
  view++;
  el("notice").textContent = "";
  for (const [name, zh, en] of pages) {
    el("nav-" + name).classList.toggle("active", name === id);
    el("nav-" + name).setAttribute("aria-current", name === id ? "page" : "false");
    if (name === id) el("title").textContent = tr(zh, en);
  }
  const library = ["local", "science", "report"].includes(id);
  for (const section of ["search", "plan", "settings"]) el(section).hidden = id !== section;
  el("new").hidden = id === "search";
  el("metrics").hidden = el("queue").hidden = !["home", "queue"].includes(id);
  el("speed").hidden = el("snapshot").hidden = id !== "queue";
  el("library").hidden = !library;
  if (library) libraryView();
  if (id === "queue") {
    chart();
    details();
  }
  if (id === "plan") review();
}
function directories() {
  if (!config) return;
  const dirs = new Map([[config.output, ""]]);
  for (const j of state.jobs || []) if (!dirs.has(j.output_dir)) dirs.set(j.output_dir, j.job_id);
  const list = el("dataset"),
    previous = list.selectedOptions[0]?.text;
  if (JSON.stringify([...dirs]) === list.dataset.entries) return;
  list.dataset.entries = JSON.stringify([...dirs]);
  list.replaceChildren(...Array.from(dirs, ([name, id]) => new Option(name, id, false, name === previous)));
  if (previous && previous !== list.selectedOptions[0]?.text && !el("library").hidden) libraryView();
}
function download(name, body) {
  const a = node("a", "");
  a.download = name;
  a.href = URL.createObjectURL(new Blob([body], { type: "text/html;charset=utf-8" }));
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}
function libraryView() {
  view++;
  el("summary").replaceChildren();
  el("results").replaceChildren();
  el("notice").textContent = "";
  const actions =
    page === "local"
      ? [
          ["verify", "核验 SHA-256", "Verify SHA-256"],
          ["versions", "检查在线版本", "Check online versions"],
        ]
      : page === "science"
        ? [["science", "检查 NetCDF", "Check NetCDF"]]
        : [["report", "生成溯源报告", "Generate report"]];
  el("actions").replaceChildren(
    ...actions.map(([action, zh, en]) =>
      button(
        tr(zh, en),
        () =>
          task(async () => {
            const current = view;
            const r = await workspace(action, { job: el("dataset").value });
            if (current !== view) return;
            const d = r.data || r;
            const summary = el("summary");
            summary.replaceChildren();
            const rows = (titles, values) => table("results", titles.split("|"), values);
            if (action === "verify") {
              summary.append(
                node(
                  "p",
                  tr("SHA-256 通过 ", "SHA-256 verified ") +
                    d.ok +
                    " / " +
                    d.total +
                    tr(" · 无校验值 ", " · No checksum ") +
                    d.no_checksum +
                    tr(" · 失败 ", " · Failed ") +
                    d.failed +
                    tr(" · 可读性待检查 ", " · Readability pending ") +
                    d.checks_pending,
                ),
              );
              rows(
                ["文件", "状态", "SHA-256"].map(translate).join("|"),
                d.results.map((f) => [f.filename, f.status, f.actual_sha256]),
              );
            } else if (action === "versions") {
              summary.append(
                node(
                  "p",
                  tr("当前版本 ", "Current ") +
                    d.current +
                    " / " +
                    d.total +
                    tr(" · 错误 ", " · Errors ") +
                    d.errors,
                ),
              );
              rows(
                tr("文件|状态|最新版本|说明", "File|Status|Latest|Details"),
                d.results.map((f) => [f.filename, f.status, f.latest_version, f.message]),
              );
            } else if (action === "science") {
              summary.append(
                node(
                  "p",
                  d.detail ||
                    d.status +
                      tr(" · 缺少试验 ", " · Missing experiments ") +
                      JSON.stringify(d.missing_experiments) +
                      tr(" · 混合成员或网格 ", " · Mixed members or grids ") +
                      JSON.stringify(d.mixed_members_or_grids),
                ),
              );
              rows(
                tr(
                  "文件|模式|成员|网格|开始|结束|日历|单位|检查结果",
                  "File|Model|Member|Grid|Start|End|Calendar|Units|Findings",
                ),
                d.files.map((f) => [
                  f.filename,
                  f.model,
                  f.member,
                  f.grid,
                  f.start,
                  f.end,
                  f.calendar,
                  f.units,
                  f.issues.join(", ") || "OK",
                ]),
              );
            } else {
              summary.append(
                node(
                  "p",
                  d.summary.status +
                    " · SHA-256 " +
                    d.summary.verified +
                    " / " +
                    d.summary.files +
                    " · NetCDF " +
                    d.summary.science,
                ),
              );
              rows(
                tr("文件|模式|版本|来源|主机|校验|SHA-256", "File|Model|Version|Source|Host|Check|SHA-256"),
                d.records.map((f) => [f.file, f.model, f.version, f.source, f.host, f.check, f.actual]),
              );
            }
            if (r.html)
              summary.append(
                button(tr("导出 HTML", "Export HTML"), () => download(action + ".html", r.html)),
              );
          }),
        "primary",
      ),
    ),
  );
}
function review() {
  const panel = el("review");
  panel.replaceChildren();
  el("files").hidden = true;
  const edit = button(tr("修改检索条件", "Edit search"), () => show("search"));
  if (!reviewing) {
    panel.append(node("p", tr("尚未生成计划。请先检索数据。", "Search for data to prepare a plan.")), edit);
    return;
  }
  const { plan: p, plan_id, reason, stage } = reviewing;
  const size = (n) => {
    const i = n >= 1e12 ? 4 : n >= 1e9 ? 3 : n >= 1e6 ? 2 : n >= 1e3 ? 1 : 0;
    return (
      (n / 1000 ** i).toLocaleString(english ? "en" : "zh", { maximumFractionDigits: 3 }) +
      " " +
      ["B", "KB", "MB", "GB", "TB"][i]
    );
  };
  panel.append(
    node(
      "h2",
      p.query.project.toUpperCase() +
        " · " +
        p.query.experiment_id.join(", ") +
        " · " +
        p.query.variable_id.join(", "),
    ),
    node("p", p.output_dir),
    node(
      "p",
      tr("待下载 ", "To download ") +
        p.files_to_download +
        " / " +
        p.total_files +
        " · " +
        size(p.bytes_to_download) +
        tr(" · 可用磁盘 ", " · Free disk ") +
        size(p.free_disk_bytes),
    ),
    node("p", plan_id || tr("未找到文件", "No files found")),
  );
  for (const message of [
    ...p.notices,
    ...p.hints.map((h) => h.message),
    ...p.warnings.map((w) => w.field + " · " + w.top_values.join(", ") + " · " + w.suggestion),
  ])
    panel.append(node("p", message));
  if (!p.disk_ok) panel.append(node("p", tr("磁盘空间不足", "Insufficient disk space")));
  const bar = node("nav", "");
  bar.append(edit);
  panel.append(bar);
  if (!plan_id) return;
  el("files").hidden = false;
  table(
    "files",
    tr(
      "文件|模式|成员|网格|版本|大小|状态|来源|副本|SHA-256",
      "File|Model|Member|Grid|Version|Size|Status|Source|Replicas|SHA-256",
    ).split("|"),
    p.files.map((f) => [
      f.filename,
      f.source_id,
      f.member,
      f.grid,
      f.dataset_version,
      f.size_bytes == null ? "?" : size(f.size_bytes),
      f.status,
      f.source,
      f.replica_count,
      f.sha256,
    ]),
  );
  if (!p.files_to_download)
    panel.append(node("p", tr("本地已具备全部文件，无需下载。", "All files already available locally.")));
  if (!p.disk_ok || p.warnings.length || !p.files_to_download) return;
  const check = document.createElement("input");
  check.type = "checkbox";
  if (reason && stage === "review") {
    const label = node(
      "label",
      tr("确认大容量或未知大小的下载 · ", "Confirm large or unknown transfer · ") + reason,
    );
    label.prepend(check);
    bar.before(label);
  }
  if (stage === "review") {
    const approve = button(
      tr("批准此计划", "Approve plan"),
      () =>
        task(async () => {
          await workspace("approve", { plan_id, confirm_large: check.checked });
          reviewing.stage = "approved";
          review();
        }),
      "primary",
    );
    approve.disabled = !!reason;
    check.onchange = () => (approve.disabled = !check.checked);
    bar.append(approve);
  } else if (stage === "approved")
    bar.append(
      button(
        tr("启动后台下载", "Start download"),
        () =>
          task(async () => {
            const r = await workspace("run", { plan_id });
            reviewing.stage = "started";
            select(r.job_id);
          }),
        "primary",
      ),
    );
  else bar.append(node("p", tr("已启动", "Started")));
}
function setup(data) {
  config = data;
  el("version").textContent = "cmipget v" + data.version;
  document
    .querySelectorAll(".path")
    .forEach((e) => (e.textContent = tr("下载目录 · ", "Output · ") + data.output));
  for (const [k, v] of Object.entries(data.values)) {
    const input = el("options").elements.namedItem(k);
    if (input.type === "checkbox") input.checked = v;
    else input.value = v;
  }
  fieldStates(el("options"));
  directories();
}
if (english) {
  document.documentElement.lang = "en";
  document.querySelectorAll("[data-en]").forEach((e) => (e.textContent = e.dataset.en));
  el("language").textContent = "中文";
}
el("language").onclick = () => {
  sessionStorage.setItem("lang", english ? "zh" : "en");
  location.reload();
};
for (const [id, zh, en] of pages) {
  const item = button(tr(zh, en), () => show(id));
  item.id = "nav-" + id;
  el("menu").append(item);
}
el("new").onclick = () => show("search");
el("dataset").onchange = libraryView;
el("snapshot").onclick = () =>
  task(async () => download("transfers.html", (await workspace("snapshot", { job })).html));
function fieldStates(form) {
  let required = 0,
    complete = 0,
    filled = 0,
    empty = 0,
    errors = 0;
  for (const input of form.querySelectorAll("input, select")) {
    const label = input.closest("label");
    if (!label || label.hidden) continue;
    const toggle = input.type === "checkbox";
    let tag = label.querySelector(".field-state");
    if (!tag) {
      tag = node("small", "");
      tag.className = "field-state";
      tag.id = "state-" + input.name;
      input.setAttribute("aria-describedby", tag.id);
      if (toggle) label.append(tag);
      else {
        label.classList.add("field");
        const heading = label.querySelector("span");
        if (input.required) heading.append(node("em", tr("必填", "Required")));
        heading.append(tag);
      }
    }
    if (toggle) {
      tag.textContent = input.disabled
        ? tr("已指定成员", "Member specified")
        : input.checked
          ? tr("已开启", "On")
          : tr("已关闭", "Off");
      tag.dataset.state = input.checked && !input.disabled ? "filled" : "empty";
      continue;
    }
    const value = input.value.trim();
    let error = "";
    if (input.required && !value.replaceAll(",", "").trim()) error = tr("必填未填", "Required field missing");
    if (input.name === "years" && value) {
      const m = value.match(/^(\d{4})(?:\s*[-–:]\s*(\d{4}))?$/);
      if (!m || (m[2] && m[1] > m[2])) error = tr("请输入年份或升序范围", "Enter a year or ascending range");
    }
    if (
      input.type === "number" &&
      (input.validity.badInput ||
        input.validity.rangeUnderflow ||
        input.validity.rangeOverflow ||
        input.validity.stepMismatch)
    )
      error = tr("整数 ", "Integer ") + input.min + "–" + input.max;
    input.setCustomValidity(error);
    input.setAttribute("aria-invalid", String(!!error));
    if (input.required) {
      required++;
      if (!error) complete++;
    }
    if (error) errors++;
    else if (value) filled++;
    else empty++;
    label.dataset.state = error ? "error" : value ? "filled" : "empty";
    tag.textContent = error ? "! " + error : value ? tr("✓ 已填", "✓ Filled") : tr("未填", "Unfilled");
  }
  const summary = form.querySelector(".field-summary");
  summary.textContent = [
    tr("必填 ", "Required ") + complete + "/" + required,
    tr("已填 ", "Filled ") + filled,
    tr("未填 ", "Unfilled ") + empty,
    errors ? tr("待检查 ", "Check ") + errors : "",
  ]
    .filter(Boolean)
    .join("  ·  ");
  summary.classList.toggle("invalid", errors > 0);
}
const form = el("search");
form.oninput = form.onchange = () => {
  const six = form.elements.project.value === "cmip6";
  el("tableField").hidden = form.elements.table_id.disabled = !six;
  el("regionField").hidden = form.elements.region.disabled = six;
  el("brandField").hidden = form.elements.branding_suffix.disabled = six;
  form.elements.one_member.disabled = !!form.elements.variant_label.value.trim();
  fieldStates(form);
};
form.onchange();
form.onsubmit = (e) => {
  e.preventDefault();
  task(async () => {
    const query = Object.fromEntries(
      [...new FormData(form)].map(([k, v]) => [k, v.trim()]).filter(([, v]) => v),
    );
    query.one_member = !query.variant_label && form.elements.one_member.checked;
    reviewing = await workspace("plan", { query });
    sessionStorage.setItem("plan_id", reviewing.plan_id || "");
    show("plan");
  });
};
el("options").oninput = () => fieldStates(el("options"));
el("options").onsubmit = (e) => {
  e.preventDefault();
  task(async () => {
    const values = {};
    for (const input of el("options").elements)
      if (input.name) values[input.name] = input.type === "checkbox" ? input.checked : Number(input.value);
    setup(await workspace("settings", { values }));
    el("notice").textContent = tr("已保存", "Saved");
  });
};
el("doctor").onclick = () =>
  task(async () => {
    const r = await workspace("doctor");
    el("health").textContent =
      r.status + " · " + (r.free_bytes / 1e9).toFixed(1) + " GB · " + tr("可写 ", "Writable ") + r.writable;
    table(
      "checks",
      tr("类型|主机|状态", "Type|Host|Status").split("|"),
      r.checks.map((c) => [c.kind, c.host, c.error || c.http || c.ok]),
    );
  });
show("home");
task(async () => {
  setup(await workspace("settings"));
  const plan_id = sessionStorage.getItem("plan_id");
  if (plan_id) {
    reviewing = await workspace("inspect", { plan_id });
    for (const [key, value] of Object.entries(reviewing.plan.query)) {
      const input = form.elements.namedItem(key);
      if (!input) continue;
      if (input.type === "checkbox") input.checked = value;
      else input.value = value ?? "";
    }
    form.onchange();
    if (page === "plan") review();
  }
});
window.onresize = chart;
refresh();
setInterval(refresh, 3000);
