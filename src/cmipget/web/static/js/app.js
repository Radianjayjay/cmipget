if (english) {
  document.documentElement.lang = "en";
  document.querySelectorAll("[data-en]").forEach((e) => (e.textContent = e.dataset.en));
  el("language").textContent = "中文";
} else if (document.title === "cmipget · Workspace") {
  document.title = "cmipget · 下载中心";
}
el("language").onclick = () => { sessionStorage.setItem("lang", english ? "zh" : "en"); location.reload(); };
for (const [list, parent, prefix] of [[pages, "menu", "nav-"], [libraryPages, "tools", "tool-"]])
  for (const [id, zh, en] of list) el(parent).append(Object.assign(button(tr(zh, en), () => show(id)), { id: prefix + id }));
el("stepSearch").onclick = el("new").onclick = () => show("search");
el("stepPlan").onclick = () => show("plan");
el("dataset").onchange = libraryView;

for (const [id, action] of [["pauseAll", "pause"], ["resumeAll", "resume"], ["applyLimits", "limits"]]) {
  el(id).onclick = () => task(async () => {
    // The home snapshot contains only the five most recent jobs.
    const { jobs } = await request("/state?summary=1");
    const targets = jobs.filter((j) => (action === "resume" ? j.status === "paused" : ["running", "queued"].includes(j.status)));
    if (!targets.length) return;
    const limits = action === "limits" && config ? { concurrency: config.values.concurrency, rate_limit_kib: config.values.rate_limit_kib } : undefined;
    if (action === "limits" && !limits) return;
    if (limits && !confirm(tr("重新打开活动任务并从断点恢复？", "Restart active transfers from saved ranges?"))) return;
    const errors = [];
    for (const j of targets) {
      try { await request("/control", { job: j.job_id, action, digest: j.authorization.plan_sha256 || "", limits }); }
      catch (e) { errors.push(j.job_id + " " + e.message); }
    }
    el("notice").textContent = errors.join(" · "); refresh();
  });
}
el("snapshot").onclick = () => task(async () => download("transfers.html", (await workspace("snapshot", { job })).html));

const form = el("search");
let formRevision = 0;
form.oninput = form.onchange = (event) => {
  if (event) formRevision++;
  if (event?.target?.dataset) event.target.dataset.touched = "1";
  if (event && reviewing) { reviewing = null; sessionStorage.removeItem("plan_id"); el("stepPlan").disabled = true; }
  const six = form.elements.project.value === "cmip6";
  el("tableField").hidden = form.elements.table_id.disabled = !six;
  el("regionField").hidden = form.elements.region.disabled = six;
  el("brandField").hidden = form.elements.branding_suffix.disabled = six;
  form.elements.experiment_id.setAttribute("list", six ? "exp-cmip6" : "exp-cmip7");
  form.elements.source_id.setAttribute("list", six ? "models-cmip6" : "models-cmip7");
  form.elements.source_id.placeholder = six ? "ACCESS-CM2" : "ACCESS-ESM1-6";
  form.elements.one_member.disabled = !!form.elements.variant_label.value.trim();
  fieldStates(form);
};
form.addEventListener("invalid", () => { form.dataset.submitted = "1"; fieldStates(form); }, true);
form.onchange();
form.onsubmit = (e) => {
  e.preventDefault();
  task(async () => {
    const query = Object.fromEntries([...new FormData(form)].map(([k, v]) => [k, v.trim()]).filter(([, v]) => v));
    query.one_member = !query.variant_label && form.elements.one_member.checked;
    const current = view, revision = formRevision, result = await workspace("plan", { query });
    if (current !== view || revision !== formRevision) return;
    reviewing = result; el("stepPlan").disabled = false;
    sessionStorage.setItem("plan_id", reviewing.plan_id || ""); show("plan");
  });
};
el("options").oninput = () => fieldStates(el("options"));
el("options").onsubmit = (e) => {
  e.preventDefault();
  task(async () => {
    const values = {};
    for (const i of el("options").elements) if (i.name) values[i.name] = i.type === "checkbox" ? i.checked : Number(i.value);
    setup(await workspace("settings", { values })); el("notice").textContent = tr("已保存", "Saved");
  });
};
el("doctor").onclick = () => task(async () => {
  const r = await workspace("doctor");
  el("health").textContent = r.status + " · " + formatSize(r.free_bytes) + " · " + tr("可写 ", "Writable ") + (r.writable ? tr("是", "yes") : tr("否", "no"));
  table("checks", tr("类型|主机|状态", "Type|Host|Status"), r.checks.map((c) => [c.kind, c.host, c.error || c.http || c.ok]));
});
async function refreshSpace() {
  if (document.hidden || page !== "home") return;
  try { showSpace((await workspace("space")).free_bytes); } catch { showSpace(null); }
}
setInterval(refreshSpace, 30000);
document.addEventListener("visibilitychange", () => { refreshSpace(); if (!document.hidden) refresh(); });
show("home");
task(async () => {
  setup(await workspace("settings"));
  const plan_id = sessionStorage.getItem("plan_id");
  if (!plan_id) return;
  reviewing = await workspace("inspect", { plan_id });
  fillForm(form, reviewing.plan.query); form.onchange();
  el("stepPlan").disabled = false; if (page === "plan") review();
});
window.onresize = () => { if (page === "transfer") chart(); };
refresh(); setInterval(() => { if (!document.hidden) refresh(); }, 3000);
