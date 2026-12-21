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
