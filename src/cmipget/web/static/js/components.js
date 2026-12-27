const node = (tag, value, cls = "") => {
  const x = document.createElement(tag);
  x.textContent = translate(value) ?? "—";
  if (cls) x.className = cls;
  return x;
};
const mk = (tag, cls, ...kids) => {
  const x = document.createElement(tag);
  if (cls) x.className = cls;
  x.append(...kids); return x;
};
const button = (label, fn, style = "") => Object.assign(node("button", label, style), { onclick: fn });
const mb = (n) => (n / 1e6).toFixed(2);
const when = (t) => new Date(t * 1000).toLocaleTimeString();
const formatSize = (bytes) => {
  if (bytes == null) return "—";
  const i = Math.max(0, Math.min(4, Math.floor(Math.log10(bytes || 1) / 3)));
  return Number((bytes / 1000 ** i).toFixed(2)) + " " + ["B", "KB", "MB", "GB", "TB"][i];
};
function fillForm(form, values) {
  for (const [k, v] of Object.entries(values)) {
    const input = form.elements.namedItem(k);
    if (input) input.type === "checkbox" ? (input.checked = v) : (input.value = v ?? "");
  }
}
function setNavActive(active, setTitle = true) {
  for (const [name, zh, en] of pages) {
    const link = el("nav-" + name), on = name === active;
    link.classList.toggle("active", on); link.setAttribute("aria-current", on ? "page" : "false");
    if (on && setTitle) el("title").textContent = tr(zh, en);
  }
}
function table(id, fields, rows) {
  const wrap = el(id), t = node("table", ""), h = t.createTHead().insertRow(), body = t.createTBody();
  (typeof fields === "string" ? fields.split("|") : fields).forEach((f) => h.append(node("th", f)));
  for (const row of rows) {
    const trEl = body.insertRow();
    for (const val of row) {
      const c = trEl.insertCell();
      if (val instanceof Node) c.append(val); else c.textContent = c.title = val ?? "—";
    }
  }
  const pos = [wrap.scrollLeft, wrap.scrollTop];
  wrap.replaceChildren(rows.length ? t : node("p", "暂无记录")); wrap.scrollTo(...pos);
}
