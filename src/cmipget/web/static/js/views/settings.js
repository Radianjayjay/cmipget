function showSpace(bytes) {
  el("space").textContent = tr("可用空间 ", "Free ") + formatSize(bytes);
}
function setup(data) {
  config = data;
  el("location").textContent = data.output;
  showSpace(data.free_bytes);
  document.querySelectorAll(".path").forEach((e) => (e.textContent = tr("下载目录 · ", "Output · ") + data.output));
  fillForm(el("options"), data.values);
  fieldStates(el("options"));
  directories();
}
