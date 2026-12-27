const key = location.hash.slice(1) || sessionStorage.getItem("cmipget");
if (location.hash) {
  if (key !== sessionStorage.getItem("cmipget")) sessionStorage.removeItem("plan_id");
  sessionStorage.setItem("cmipget", key);
  history.replaceState(null, "", location.pathname);
}
async function request(url, payload) {
  const r = await fetch(url, {
    method: payload ? "POST" : "GET",
    headers: { "X-Cmipget-Key": key || "", "Content-Type": "application/json" },
    body: payload ? JSON.stringify(payload) : undefined,
  });
  if (r.status === 403) {
    const err = Error(tr("授权失效，请重新打开终端打印的完整链接", "Reopen the full terminal link to authenticate"));
    err.status = 403;
    throw err;
  }
  const text = await r.text();
  let d = {};
  try { d = text ? JSON.parse(text) : {}; }
  catch {
    if (r.ok) throw Error(tr("服务器返回了不完整的响应", "Malformed server response"));
    d = { error: text || String(r.status) };
  }
  if (!r.ok) {
    const err = Error(d.error || String(r.status));
    err.status = r.status;
    throw err;
  }
  return d;
}
