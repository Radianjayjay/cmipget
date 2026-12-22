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
  if (r.status === 403)
    throw Error(
      tr("授权失效，请重新打开终端打印的完整链接", "Reopen the full terminal link to authenticate"),
    );
  const d = await r.json();
  if (!r.ok) throw Error(d.error || r.status);
  return d;
}
