function directories() {
  if (!config) return;
  const dirs = new Map([[config.output, ""]]), plans = new Map();
  for (const j of state.jobs || []) {
    if (!dirs.has(j.output_dir)) dirs.set(j.output_dir, j.job_id);
    const id = j.authorization.approved_id;
    if (page === "report" && id && !plans.has(id)) plans.set(id, j);
  }
  const options = [
    ...Array.from(dirs, ([path, id]) => [id, tr("整个目录 · ", "Directory · ") + path]),
    ...Array.from(plans, ([id, j]) => ["plan:" + j.job_id, tr("计划 · ", "Plan · ") + id.slice(0, 12) + " · " + j.output_dir]),
  ];
  const list = el("dataset"), previous = list.value, sig = JSON.stringify(options);
  if (sig === list.dataset.entries) return;
  list.dataset.entries = sig;
  list.replaceChildren(...options.map(([val, lbl]) => new Option(lbl, val, false, val === previous)));
  if (previous !== list.value && !el("library").hidden) libraryView();
}
function download(name, body) {
  const mime = name.endsWith(".csv") ? "text/csv;charset=utf-8" : name.endsWith(".json") ? "application/json" : "text/html;charset=utf-8";
  const a = Object.assign(node("a", ""), { download: name, href: URL.createObjectURL(new Blob([body], { type: mime })) });
  a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}
const libraryRenderers = {
  verify: (d) => [
    tr("SHA-256 通过 ", "SHA-256 verified ") + d.ok + " / " + d.total + tr(" · 无校验值 ", " · No checksum ") +
      d.no_checksum + tr(" · 失败 ", " · Failed ") + d.failed + tr(" · 待查可读性 ", " · Readability pending ") + d.checks_pending,
    ["文件", "状态", "SHA-256"], d.results.map((f) => [f.filename, f.status, f.actual_sha256]),
  ],
  versions: (d) => [
    tr("当前版本 ", "Current ") + d.current + " / " + d.total + tr(" · 错误 ", " · Errors ") + d.errors,
    tr("文件|状态|最新版本|说明", "File|Status|Latest|Details"), d.results.map((f) => [f.filename, f.status, f.latest_version, f.message]),
  ],
  science: (d) => [
    d.detail || d.status + tr(" · 缺少试验 ", " · Missing experiments ") + JSON.stringify(d.missing_experiments) +
      tr(" · 混合成员或网格 ", " · Mixed members or grids ") + JSON.stringify(d.mixed_members_or_grids),
    tr("文件|模式|成员|网格|开始|结束|日历|单位|检查结果", "File|Model|Member|Grid|Start|End|Calendar|Units|Findings"),
    d.files.map((f) => [f.filename, f.model, f.member, f.grid, f.start, f.end, f.calendar, f.units, f.issues.join(", ") || "OK"]),
  ],
  report: (d) => [
    d.summary.status + " · SHA-256 " + d.summary.verified + " / " + d.summary.files + " · NetCDF " + d.summary.science,
    tr("文件|模式|版本|来源|主机|校验|SHA-256", "File|Model|Version|Source|Host|Check|SHA-256"),
    d.records.map((f) => [f.file, f.model, f.version, f.source, f.host, f.check, f.actual]),
  ],
};
function libraryView() {
  view++; el("summary").replaceChildren(); el("results").replaceChildren(); el("notice").textContent = "";
  const actions = {
    local: [["verify", "核验 SHA-256", "Verify SHA-256"], ["versions", "核对线上版本", "Check latest versions"]],
    science: [["science", "检查 NetCDF", "Check NetCDF"]], report: [["report", "生成下载报告", "Generate report"]],
  }[page];
  el("actions").replaceChildren(...actions.map(([action, zh, en]) => button(tr(zh, en), () => task(async () => {
    const current = view, sel = el("dataset").value;
    const r = await workspace(action, { job: sel.replace(/^plan:/, ""), scope: sel.startsWith("plan:") ? "plan" : "directory" });
    if (current !== view) return;
    const d = r.data || r, summary = el("summary"), [text, cols, rows] = libraryRenderers[action](d);
    summary.replaceChildren(node("p", text)); table("results", cols, rows);
    if (d.summary?.matrix?.length) {
      summary.append(mk("details", "", node("summary", tr("计划覆盖情况", "Plan coverage")), ...d.summary.matrix.map((c) =>
        node("p", [c.model, c.experiment, c.variable, c.member, c.grid, c.frequency, c.years,
          c.expected == null ? c.status : c.verified + "/" + c.expected, c.missing ? tr("缺失 ", "Missing ") + c.missing : ""].filter(Boolean).join(" · ")))));
    }
    if (r.csv !== undefined)
      summary.append(button(tr("导出 CSV", "Export CSV"), () => download("report.csv", r.csv)),
        button(tr("导出 JSON", "Export JSON"), () => download("report.json", JSON.stringify(d, null, 2))));
    if (r.html) summary.append(button(tr("导出 HTML", "Export HTML"), () => download(action + ".html", r.html)));
  }), "primary")));
}
