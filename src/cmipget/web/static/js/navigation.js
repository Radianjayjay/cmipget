const pages = [
  ["home", "首页", "Home"], ["search", "新建下载", "New download"], ["queue", "进行中", "Active"],
  ["done", "已完成", "Completed"], ["issues", "异常与取消", "Issues & cancelled"], ["settings", "设置", "Settings"],
];
const libraryPages = [
  ["done", "下载记录", "History"], ["local", "本地校验", "Local data"],
  ["science", "科学审计", "Audit"], ["report", "科研报告", "Reports"],
];
let page = "home", config, reviewing = null, working = false, view = 0;
const workspace = (action, fields = {}) => request("/workspace", { action, ...fields });

async function task(fn) {
  if (working) {
    el("notice").textContent = tr("上一项操作仍在进行，请稍候…", "Another request is still running; please wait…");
    return;
  }
  working = true; el("notice").textContent = ""; el("pending").textContent = tr("处理中…", "Working…");
  try { await fn(); } catch (e) { el("notice").textContent = e.message; }
  finally { working = false; el("pending").textContent = ""; }
}
function show(id) {
  const leavingHome = page === "home" && id !== "home";
  page = id; view++; el("notice").textContent = "";
  if (leavingHome && id !== "transfer") refresh();
  if (id === "home" && config) refreshSpace();
  const library = ["local", "science", "report"].includes(id);
  const parent = library ? "done" : id === "plan" ? "search" : id === "transfer" ? group(selected()) : id;
  setNavActive(parent);
  if (id === "transfer") el("title").textContent = tr("下载详情", "Transfer details");
  for (const s of ["search", "plan", "settings"]) el(s).hidden = id !== s;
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
  el("stepPlan").disabled = !reviewing; el("stepPlan").classList.toggle("active", id === "plan");
  if (library) { directories(); libraryView(); }
  if (id === "plan") review();
  draw(); window.scrollTo(0, 0);
}
