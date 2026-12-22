const pages = [
  ["home", "首页", "Home"],
  ["search", "新建下载", "New download"],
  ["queue", "进行中", "Active"],
  ["done", "已完成", "Completed"],
  ["issues", "异常与取消", "Issues & cancelled"],
  ["settings", "设置", "Settings"],
];
const libraryPages = [
  ["done", "下载记录", "History"],
  ["local", "本地校验", "Local data"],
  ["science", "科学审计", "Audit"],
  ["report", "科研报告", "Reports"],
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
  const leavingHome = page === "home" && id !== "home";
  page = id;
  if (leavingHome && id !== "transfer") refresh();
  if (id === "home" && config) refreshSpace();
  view++;
  el("notice").textContent = "";
  const library = ["local", "science", "report"].includes(id);
  const parent = library ? "done" : id === "plan" ? "search" : id === "transfer" ? group(selected()) : id;
  for (const [name, zh, en] of pages) {
    const link = el("nav-" + name);
    link.classList.toggle("active", name === parent);
    link.setAttribute("aria-current", name === parent ? "page" : "false");
    if (name === parent) el("title").textContent = tr(zh, en);
  }
  if (id === "transfer") el("title").textContent = tr("下载详情", "Transfer details");
  for (const section of ["search", "plan", "settings"]) el(section).hidden = id !== section;
  el("new").hidden = ["search", "plan", "transfer"].includes(id);
  el("welcome").hidden = id !== "home";
  el("queue").hidden = !["home", "queue", "done", "issues"].includes(id);
  el("speed").hidden = id !== "transfer";
  el("library").hidden = !library;
  el("tools").hidden = parent !== "done" || id === "transfer";
  for (const [name] of libraryPages) el("tool-" + name).classList.toggle("active", name === id);
  el("steps").hidden = parent !== "search";
  el("stepSearch").classList.toggle("active", id === "search");
  el("steps").lastElementChild.classList.remove("active");
  el("stepPlan").disabled = !reviewing;
  el("stepPlan").classList.toggle("active", id === "plan");
  if (library) {
    directories();
    libraryView();
  }
  if (id === "plan") review();
  draw();
  window.scrollTo(0, 0);
}
