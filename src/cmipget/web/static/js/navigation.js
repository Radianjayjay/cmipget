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
  if (library) { directories(); libraryView(); }
  if (id === "queue") {
    chart();
    details();
  }
  if (id === "plan") review();
}
