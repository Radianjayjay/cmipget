"use strict";
const el = (id) => document.getElementById(id);
const key = location.hash.slice(1) || sessionStorage.getItem("cmipget");
if (location.hash) {
  if (key !== sessionStorage.getItem("cmipget")) sessionStorage.removeItem("plan_id");
  sessionStorage.setItem("cmipget", key);
  history.replaceState(null, "", location.pathname);
}
let filePage = 0,
  job = "",
  offset = 0,
  events = [],
  tab = "文件",
  state = {},
  audit = null,
  busy = false;
