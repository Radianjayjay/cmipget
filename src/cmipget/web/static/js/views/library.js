function directories() {
  if (!config) return;
  const dirs = new Map([[config.output, ""]]), plans = new Map();
  for (const j of state.jobs || []) {
    if (!dirs.has(j.output_dir)) dirs.set(j.output_dir, j.job_id);
    const id = j.authorization.approved_id;
    if (page === "report" && id && !plans.has(id)) plans.set(id, j);
  }
  const options = Array.from(dirs, ([path, id]) => [id, tr("整个目录 · ", "Directory · ") + path]);
  for (const [id, j] of plans)
    options.push(["plan:" + j.job_id, tr("计划 · ", "Plan · ") + id.slice(0,12) + " · " + j.output_dir]);
  const list = el("dataset"), previous = list.value;
  const signature = JSON.stringify(options);
  if (signature === list.dataset.entries) return;
  list.dataset.entries = signature;
  list.replaceChildren(...options.map(([value, label]) => new Option(label, value, false, value === previous)));
  if (previous !== list.value && !el("library").hidden) libraryView();
}
function download(name, body) {
  const a = node("a", "");
  a.download = name;
  a.href = URL.createObjectURL(new Blob([body], { type: name.endsWith(".csv") ? "text/csv;charset=utf-8" : name.endsWith(".json") ? "application/json" : "text/html;charset=utf-8" }));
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
            const selection = el("dataset").value;
            const r = await workspace(action, { job: selection.replace(/^plan:/, ""),
              scope: selection.startsWith("plan:") ? "plan" : "directory" });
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
            if (d.summary?.matrix?.length) {
              const panel = node("details","");
              panel.append(node("summary",tr("计划覆盖情况","Plan coverage")));
              for (const cell of d.summary.matrix) {
                panel.append(node("p",[cell.model,cell.experiment,cell.variable,cell.member,cell.grid,cell.frequency,cell.years,
                  cell.expected == null ? cell.status : cell.verified + "/" + cell.expected, cell.missing ? tr("缺失 ","Missing ") + cell.missing : ""].filter(Boolean).join(" · ")));
              }
              summary.append(panel);
            }
            if (r.csv !== undefined) {
              summary.append(button(tr("导出 CSV","Export CSV"), () => download("report.csv",r.csv)),
                button(tr("导出 JSON","Export JSON"), () => download("report.json",JSON.stringify(d,null,2))));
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
