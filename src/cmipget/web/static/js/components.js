const node = (tag, value) => {
  const x = document.createElement(tag);
  x.textContent = translate(value) ?? "—";
  return x;
};
const button = (label, fn, style = "") => {
  const b = node("button", label);
  b.className = style;
  b.onclick = fn;
  return b;
};
const mb = (n) => (n / 1e6).toFixed(2);
const when = (t) => new Date(t * 1000).toLocaleTimeString();
function table(id, fields, rows) {
  const wrap = el(id),
    t = node("table", ""),
    h = t.createTHead().insertRow(),
    body = t.createTBody();
  fields.forEach((f) => h.append(node("th", f)));
  for (const row of rows) {
    const tr = body.insertRow();
    for (const val of row) {
      const c = tr.insertCell();
      if (val instanceof Node) c.append(val);
      else c.textContent = c.title = val ?? "—";
    }
  }
  const pos = [wrap.scrollLeft, wrap.scrollTop];
  wrap.replaceChildren(rows.length ? t : node("p", "暂无记录"));
  wrap.scrollTo(...pos);
}
