// Standalone demo. Keep all changes in this tab and never access a local dashboard.
document.documentElement.dataset.language =
  new URLSearchParams(location.search).get("lang") === "en" ? "en" : "zh";
document.title =
  document.documentElement.dataset.language === "en"
    ? "cmipget · Download center demo"
    : "cmipget · 下载中心预览";
const sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const demoOutput = "./cmip_data",
  demoSize = 4e9;
const demoSettings = {
  concurrency: 4,
  rate_limit_kib: 0,
  segment_count: 4,
  recovery_rounds: 2,
  segmented: true,
  keep_awake: false,
};
const demoJobs = [];
const demoSpeed = (x) => Math.round(36 + 7 * Math.sin(x / 70) + 4 * Math.cos(x / 30) + 3 * Math.sin(x / 4));
function demoJob(label, status, amount, count = 24) {
  const id = "demo-" + (demoJobs.length + 1);
  const j = {
    job_id: id,
    dataset_label: label,
    status,
    output_dir: demoOutput + "/" + id,
    created_at: new Date().toISOString(),
    total_bytes: count * demoSize,
    total_files: count,
    size_known: true,
    bytes_downloaded: amount,
    skipped_files: 0,
    authorization: {},
    runtime: { ...demoSettings },
    priority: "normal",
  };
  j.tick = Date.now();
  j.elapsed = 0;
  j.startBytes = amount;
  j.history = [];
  if (status === "running" && amount && !demoJobs.some((x) => x.status === "running")) {
    const now = Math.floor(j.tick / 10000) * 10;
    for (let t = now - 1800; t < now; t += 10) j.history.push([t, demoSpeed(t)]);
  }
  demoJobs.unshift(j);
  return j;
}
demoJob("CMIP6 · CanESM5 · historical · pr · 1980–2014", "completed", 8 * demoSize, 8);
demoJob("CMIP7 · ACCESS-ESM1-6 · historical · tas · 1990–2014", "failed", 1.5e9, 3);
demoJob("CMIP6 · MPI-ESM1-2-HR · historical · tas · 1850–2014", "running", 64.89e9);

function demoFile(j, i) {
  const [project, model, experiment, variable] = j.dataset_label.split(" · ");
  return {
    filename: [variable, "Amon", model, experiment, "r" + (i + 1) + "i1p1f1", "gn"].join("_") + ".nc",
    model,
    experiment,
    project,
    member: "r" + (i + 1) + "i1p1f1",
    grid: "gn",
    calendar: "standard",
    issues: [],
  };
}
function demoState(url) {
  const now = Date.now(),
    t = Math.floor(now / 10000) * 10;
  for (const j of demoJobs) {
    const dt = Math.max(0, (now - j.tick) / 1000);
    j.tick = now;
    if (j.status === "running") {
      const rate = demoSpeed(t) * 1e6;
      const delta = Math.min(j.total_bytes - j.bytes_downloaded, rate * dt);
      j.elapsed += delta / rate;
      j.bytes_downloaded += delta;
      if (j.bytes_downloaded >= j.total_bytes) j.status = "completed";
    }
    j.session_bps = j.elapsed ? (j.bytes_downloaded - j.startBytes) / j.elapsed : 0;
    if (j.history.at(-1)?.[0] !== t) {
      j.history.push([t, j.status === "running" ? demoSpeed(t) : 0]);
      if (j.history.length > 181) j.history.shift();
    }
    j.completed_files = Math.floor(j.bytes_downloaded / demoSize);
    j.current_file = j.status === "running" ? demoFile(j, j.completed_files).filename : null;
    j.error =
      j.status === "failed" ? tr("镜像连接超时，请重试。", "Mirror timed out. Retry this transfer.") : null;
  }
  const params = new URL(url, "https://demo.invalid").searchParams;
  if (params.get("summary") === "1") return { jobs: demoJobs, events: [], offset: 0 };
  const j = demoJobs.find((x) => x.job_id === params.get("job")) || demoJobs[0];
  const files = Array.from({ length: j.total_files }, (_, i) => ({
    ...demoFile(j, i),
    host: "mirror.example",
    size: demoSize,
    reused: 0,
    active: 0,
    received: Math.max(0, Math.min(demoSize, j.bytes_downloaded - i * demoSize)),
    state:
      i < j.completed_files
        ? "VERIFIED"
        : i > j.completed_files
          ? "PENDING"
          : j.status === "running"
            ? "DOWNLOADING"
            : j.status.toUpperCase(),
    error: i === j.completed_files ? j.error : null,
  }));
  const streams = j.current_file
    ? [0, 1].map((i) => ({
        filename: j.current_file,
        host: "mirror.example",
        span: "bytes=" + (i * demoSize) / 2 + "-" + (((i + 1) * demoSize) / 2 - 1),
        bytes: (j.bytes_downloaded % demoSize) / 2,
        bps: demoSpeed(t) * 5e5,
      }))
    : [];
  const history = j.history;
  const log = files
    .slice(0, j.completed_files)
    .map((f, i) => ({ ...f, ts: t - (j.completed_files - i) * 110, event: "VERIFIED" }));
  return {
    jobs: demoJobs,
    history,
    events: log.slice(Number(params.get("offset"))),
    offset: log.length,
    data: {
      files: files.slice(j.completed_files).concat(files.slice(0, j.completed_files)),
      streams,
      host_counts: { "mirror.example": j.total_files },
      hosts: [{ host: "mirror.example", status: "OK" }],
    },
  };
}
async function request(url, body) {
  if (url.startsWith("/state?")) return demoState(url);
  const { action, query } = body;
  const j = demoJobs.find((x) => x.job_id === body.job);
  if (action === "space") return { free_bytes: 342e9 };
  if (action === "settings") {
    Object.assign(demoSettings, body.values);
    return { values: demoSettings, output: demoOutput, free_bytes: 342e9 };
  }
  if (action === "plan") {
    const values = (name, fallback) => (query[name] || fallback).split(",").map((x) => x.trim());
    const q = {
      ...query,
      source_id: values("source_id", "ACCESS-ESM1-6"),
      experiment_id: values("experiment_id", "historical"),
      variable_id: values("variable_id", "tas"),
    };
    const label = [q.project.toUpperCase(), q.source_id[0], q.experiment_id[0], q.variable_id[0], q.years]
      .filter(Boolean)
      .join(" · ");
    const files = [0, 1].map((i) => ({
      ...demoFile({ dataset_label: label }, i),
      source_id: q.source_id[0],
      size_bytes: demoSize,
      status: "download",
      source: "demo",
      replica_count: 1,
    }));
    return {
      plan_id: "demo",
      stage: "review",
      plan: {
        query: q,
        label,
        files,
        total_files: 2,
        files_to_download: 2,
        bytes_to_download: 2 * demoSize,
        disk_ok: true,
        free_disk_bytes: 342e9,
        output_dir: demoOutput,
        hints: [],
        warnings: [],
        notices: [tr("模拟清单仅展示操作流程。", "Sample files demonstrate the workflow only.")],
      },
    };
  }
  if (action === "approve") return {};
  if (action === "run") return demoJob(reviewing.plan.label, "running", 0, 2);
  if (action === "doctor")
    return {
      status: "Demo",
      free_bytes: 342e9,
      writable: true,
      checks: [{ kind: "Demo", host: "mirror.example", ok: true }],
    };
  if (action === "retry") return demoJob(j.dataset_label, "running", j.bytes_downloaded, j.total_files);
  if (url === "/control" && action !== "audit") {
    demoState("/state");
    if (action === "limits") Object.assign(j.runtime, body.limits);
    else if (["high", "normal", "low"].includes(action)) j.priority = action;
    else j.status = { pause: "paused", resume: "running", cancel: "cancelled" }[action];
    return j;
  }
  const jobs = j ? [j] : demoJobs;
  const files = jobs.flatMap((x) => Array.from({ length: x.completed_files }, (_, i) => demoFile(x, i)));
  const total = files.length;
  const detail = tr("模拟数据 · 已完成文件 ", "Demo · Completed files ") + total;
  const html = "<h1>cmipget · Demo</h1><p>" + detail + "</p>";
  if (action === "snapshot") return { html };
  if (action === "audit" || action === "science") return { detail, files, html };
  if (action === "verify" || action === "versions")
    return {
      total,
      current: total,
      ok: total,
      errors: 0,
      failed: 0,
      no_checksum: 0,
      checks_pending: 0,
      results: files.map((f) => ({ ...f, status: "Demo", actual_sha256: "—" })),
    };
  if (action === "report")
    return {
      html,
      csv: "file,source,check\n" + files.map((f) => `${f.filename},demo,Demo`).join("\n") + "\n",
      data: {
        summary: { status: "Demo", verified: total, files: total, science: "Demo" },
        records: files.map((f) => ({ ...f, file: f.filename, source: "demo", check: "Demo" })),
      },
    };
  throw Error(tr("仅限离线演示", "Offline demo only"));
}
