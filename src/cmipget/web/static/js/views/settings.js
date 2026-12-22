function showSpace(bytes) {
  el("space").textContent =
    tr("可用空间 ", "Free space ") +
    formatSize(bytes) +
    (bytes == null ? "" : " · " + new Date().toLocaleTimeString());
}
function setup(data) {
  config = data;
  el("location").textContent = data.output;
  showSpace(data.free_bytes);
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
