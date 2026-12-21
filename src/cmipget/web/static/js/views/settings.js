function setup(data) {
  config = data;
  document
    .querySelectorAll(".path")
    .forEach((e) => (e.textContent = tr("下载目录 · ", "Output · ") + data.output));
  for (const [k, v] of Object.entries(data.values)) {
    const input = el("options").elements.namedItem(k);
    if (input.type === "checkbox") input.checked = v;
    else input.value = v;
  }
  fieldStates(el("options"));
  directories();
}
