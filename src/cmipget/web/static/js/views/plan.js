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

  const unknown = p.files.some((f) => f.status === "download" && f.size_bytes == null);
  const approved = stage === "approved";
  el("stepPlan").classList.toggle("active", !approved);
  el("steps").lastElementChild.classList.toggle("active", approved);
  panel.append(
    node(
      "h2",
      [
        p.query.project.toUpperCase(),
        ...p.query.source_id,
        ...p.query.experiment_id,
        ...p.query.variable_id,
        p.query.years,
      ]
        .filter(Boolean)
        .join(" · "),
    ),
    node("p", tr("保存到 · ", "Save to · ") + p.output_dir),
    node(
      "strong",
      tr("待下载 ", "To download ") +
        p.files_to_download +
        " / " +
        p.total_files +
        " · " +
        (unknown ? tr("总大小未知", "Unknown total") : formatSize(p.bytes_to_download)) +
        tr(" · 可用空间 ", " · Free space ") +
        formatSize(p.free_disk_bytes),
    ),
  );
  if (!plan_id)
    panel.append(node("p", tr("未找到文件，请调整检索条件。", "No matches. Edit the search criteria.")));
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
      f.size_bytes == null ? "?" : formatSize(f.size_bytes),
      f.status,
      f.source,
      f.replica_count,
      f.sha256,
    ]),
  );
  if (!p.files_to_download)
    panel.append(
      node("p", tr("本地已具备全部文件，无需下载。", "All files already available locally.")),
      button(tr("本地校验", "Local data"), () => {
        show("local");
        el("dataset").value = "";
        libraryView();
      }),
    );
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
    bar.before(
      node(
        "p",
        tr(
          "核对下方文件清单。批准后还需点击启动，才会下载。",
          "Review the file list below. After approval, choose Start download to begin.",
        ),
      ),
    );
    const approve = button(
      tr("批准此计划", "Approve plan"),
      () =>
        task(async () => {
          await workspace("approve", { plan_id, confirm_large: check.checked });
          if (reviewing?.plan_id !== plan_id) return;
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
            if (reviewing?.plan_id === plan_id) reviewing.stage = "started";
            select(r.job_id);
          }),
        "primary",
      ),
    );
  else bar.append(node("p", tr("已启动", "Started")));
}
