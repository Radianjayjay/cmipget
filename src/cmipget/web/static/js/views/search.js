function fieldStates(form) {
  let required = 0,
    complete = 0,
    filled = 0,
    empty = 0,
    errors = 0;
  for (const input of form.querySelectorAll("input, select")) {
    const label = input.closest("label");
    if (!label || label.hidden) continue;
    const toggle = input.type === "checkbox";
    let tag = label.querySelector(".field-state");
    if (!tag) {
      tag = node("small", "");
      tag.className = "field-state";
      tag.id = "state-" + input.name;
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
      tag.textContent = input.disabled
        ? tr("已指定成员", "Member specified")
        : input.checked
          ? tr("已开启", "On")
          : tr("已关闭", "Off");
      tag.dataset.state = input.checked && !input.disabled ? "filled" : "empty";
      continue;
    }
    const value = input.value.trim();
    let error = "";
    if (input.required && !value.replaceAll(",", "").trim()) error = tr("必填未填", "Required field missing");
    if (input.name === "years" && value) {
      const m = value.match(/^(\d{4})(?:\s*[-–:]\s*(\d{4}))?$/);
      if (!m || (m[2] && m[1] > m[2])) error = tr("请输入年份或升序范围", "Enter a year or ascending range");
    }
    if (
      input.type === "number" &&
      (input.validity.badInput ||
        input.validity.rangeUnderflow ||
        input.validity.rangeOverflow ||
        input.validity.stepMismatch)
    )
      error = tr("整数 ", "Integer ") + input.min + "–" + input.max;
    input.setCustomValidity(error);
    input.setAttribute("aria-invalid", String(!!error));
    if (input.required) {
      required++;
      if (!error) complete++;
    }
    if (error) errors++;
    else if (value) filled++;
    else empty++;
    label.dataset.state = error ? "error" : value ? "filled" : "empty";
    tag.textContent = error ? "! " + error : value ? tr("✓ 已填", "✓ Filled") : tr("未填", "Unfilled");
  }
  const summary = form.querySelector(".field-summary");
  summary.textContent = [
    tr("必填 ", "Required ") + complete + "/" + required,
    tr("已填 ", "Filled ") + filled,
    tr("未填 ", "Unfilled ") + empty,
    errors ? tr("待检查 ", "Check ") + errors : "",
  ]
    .filter(Boolean)
    .join("  ·  ");
  summary.classList.toggle("invalid", errors > 0);
}
