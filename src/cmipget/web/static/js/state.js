"use strict";
const el = (id) => document.getElementById(id);
let filePage = 0,
  job = "",
  offset = 0,
  events = [],
  tab = "文件",
  state = {},
  audit = null,
  busy = false;
