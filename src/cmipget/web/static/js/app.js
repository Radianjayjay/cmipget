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
for (const [id, zh, en] of libraryPages) {
  const item = button(tr(zh, en), () => show(id));
  item.id = "tool-" + id;
  el("tools").append(item);
}
el("stepSearch").onclick = () => show("search");
el("stepPlan").onclick = () => show("plan");
el("new").onclick = () => show("search");
el("dataset").onchange = libraryView;
for (const [id, action] of [
  ["pauseAll", "pause"],
  ["resumeAll", "resume"],
  ["applyLimits", "limits"],
]) {
  el(id).onclick = () =>
    task(async () => {
      // The home snapshot contains only the five most recent jobs.
      const { jobs } = await request("/state?summary=1");
      const targets = jobs.filter((j) =>
        action === "resume" ? j.status === "paused" : ["running", "queued"].includes(j.status),
      );
      if (!targets.length) return;
      const limits =
        action === "limits"
          ? { concurrency: config.values.concurrency, rate_limit_kib: config.values.rate_limit_kib }
          : undefined;
      if (
        limits &&
        !confirm(tr("重新打开活动任务并从断点恢复？", "Restart active transfers from saved ranges?"))
      )
        return;
      const errors = [];
      for (const j of targets) {
        try {
          await request("/control", {
            job: j.job_id,
            action,
            digest: j.authorization.plan_sha256 || "",
            limits,
          });
        } catch (e) {
          errors.push(j.job_id + " " + e.message);
        }
      }
      el("notice").textContent = errors.join(" · ");
      refresh();
    });
}
el("snapshot").onclick = () =>
  task(async () => download("transfers.html", (await workspace("snapshot", { job })).html));
const form = el("search");
let formRevision = 0;
form.oninput = form.onchange = (event) => {
  if (event) formRevision++;
  if (event && reviewing) {
    reviewing = null;
    sessionStorage.removeItem("plan_id");
    el("stepPlan").disabled = true;
  }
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
    const current = view,
      revision = formRevision;
    const result = await workspace("plan", { query });
    if (current !== view || revision !== formRevision) return;
    reviewing = result;
    el("stepPlan").disabled = false;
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
async function refreshSpace() {
  if (document.hidden || page !== "home") return;
  try {
    const data = await workspace("space");
    showSpace(data.free_bytes);
  } catch {
    showSpace(null);
  }
}
setInterval(refreshSpace, 30000);
document.addEventListener("visibilitychange", refreshSpace);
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
    el("stepPlan").disabled = false;
    if (page === "plan") review();
  }
});
window.onresize = () => {
  if (page === "transfer") chart();
};
refresh();
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
setInterval(() => {
  if (!document.hidden) refresh();
}, 3000);
