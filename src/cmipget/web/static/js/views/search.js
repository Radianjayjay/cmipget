function fieldStates(form) {
  let req = 0, done = 0, filled = 0, empty = 0, errs = 0;
  for (const input of form.querySelectorAll("input, select")) {
    const label = input.closest("label");
    if (!label || label.hidden) continue;
    const toggle = input.type === "checkbox";
    let tag = label.querySelector(".field-state");
    if (!tag) {
      tag = Object.assign(node("small", "", "field-state"), { id: "state-" + input.name });
      input.setAttribute("aria-describedby", tag.id);
      if (toggle) label.append(tag);
      else {
        label.classList.add("field");
        const heading = label.querySelector("span");
        if (input.required) heading.append(node("em", tr("必填", "Required")));
        heading.append(tag);
      }
    }
    if (toggle) {
      tag.textContent = input.disabled ? tr("已指定成员", "Member specified") : input.checked ? tr("已开启", "On") : tr("已关闭", "Off");
      tag.dataset.state = input.checked && !input.disabled ? "filled" : "empty";
      continue;
    }
    const val = input.value.trim(), v = input.validity;
    let err = input.required && !val.replaceAll(",", "").trim() ? tr("必填未填", "Required field missing") : "";
    if (input.name === "years" && val) {
      const m = val.match(/^(\d{4})(?:\s*[-–:]\s*(\d{4}))?$/);
      if (!m || (m[2] && m[1] > m[2])) err = tr("请输入年份或升序范围", "Enter a year or ascending range");
    }
    if (input.type === "number" && (v.badInput || v.rangeUnderflow || v.rangeOverflow || v.stepMismatch))
      err = tr("整数 ", "Integer ") + input.min + "–" + input.max;
    const showErr = Boolean(err) && (
      !input.required || Boolean(val) || input.dataset.touched === "1" || form.dataset.submitted === "1"
    );
    input.setCustomValidity(err); input.setAttribute("aria-invalid", String(showErr));
    if (input.required) { req++; if (!err) done++; }
    if (showErr) errs++; else if (val) filled++; else empty++;
    label.dataset.state = showErr ? "error" : val ? "filled" : "empty";
    tag.textContent = showErr ? "! " + err : val ? tr("✓ 已填", "✓ Filled") : tr("未填", "Unfilled");
  }
  const summary = form.querySelector(".field-summary");
  summary.textContent = [
    tr("必填 ", "Required ") + done + "/" + req, tr("已填 ", "Filled ") + filled,
    tr("未填 ", "Unfilled ") + empty, errs ? tr("待检查 ", "Check ") + errs : "",
  ].filter(Boolean).join("  ·  ");
  summary.classList.toggle("invalid", errs > 0);
}
