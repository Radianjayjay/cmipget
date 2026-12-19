"""Local workspace and offline transfer and scientific reports."""

from __future__ import annotations

import asyncio
import html
import json
import secrets
import sqlite3
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

import httpx

from cmipget import operations
from cmipget.client import CMIPClient
from cmipget.diagnostics import doctor
from cmipget.jobs import control, get_job, list_jobs
from cmipget.models import DownloadConfig, Query, __version__
from cmipget.planner import verify_manifest
from cmipget.recovery import _open, diagnose, journal_path
from cmipget.report import render_report, report
from cmipget.science import scientific_audit


def render(data: dict, live=False) -> str:
    files = data["files"]
    science = "coverage" in data

    def table(head, rows):
        return (
            "<div><table><thead><tr>"
            + "".join(f"<th>{k}</th>" for k in head.split())
            + (
                "</tr></thead><tbody>"
                + "".join(
                    "<tr>" + "".join(f"<td>{html.escape(str(v))}</td>" for v in row) + "</tr>"
                    for row in rows
                )
                + "</tbody></table></div>"
            )
        )

    refresh = '<meta http-equiv="refresh" content="5">' if live else ""
    page = f"""<!doctype html><html lang="en"><meta charset="utf-8">{refresh}
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>cmipget · Report</title><style>
body{{background:#f4f7fa;color:#12304b;font:15px system-ui;margin:4vw auto;width:min(92%,1120px)}}
div{{overflow:auto;max-height:65vh;background:white;border-radius:14px;margin:1em auto}}
table{{width:100%;text-align:left;border-collapse:collapse}}th,td{{padding:12px;
border-bottom:1px solid #e2edf5;white-space:nowrap}}th{{position:sticky;top:0;background:#dceeed}}
progress{{width:100%;height:18px;accent-color:#007f77}}h1{{letter-spacing:-.04em}}
</style><h1>cmipget · {"Scientific audit" if science else "Transfers"}</h1>"""
    if science:
        page += f"<h2>{html.escape(data['status'])}</h2>"
        page += table(
            "Model Experiments Missing",
            [
                (k, ", ".join(v), ", ".join(data["missing_experiments"].get(k, [])))
                for k, v in data["coverage"].items()
            ],
        )
        if data["mixed_members_or_grids"]:
            page += table("Model Variable Frequency", data["mixed_members_or_grids"])
        return (
            page
            + table(
                "File Member Grid From To Calendar Units Findings",
                [
                    [
                        r["filename"],
                        *(
                            r.get(k, "")
                            for k in ("member", "grid", "start", "end", "calendar", "units")
                        ),
                        " · ".join(r["issues"]) or "OK",
                    ]
                    for r in files
                ],
            )
            + "</html>"
        )
    done = sum(data["states"].get(k, 0) for k in ("VERIFIED", "COMPLETE"))
    page += f"<h2>{done} / {len(files)} completed</h2>"
    page += f'<progress aria-label="Files" value="{done}" max="{max(1, len(files))}"></progress>'
    if data["eta_seconds"]:
        page += f"<p>ETA based on last hour: {data['eta_seconds'] / 3600:.1f} h</p>"
    page += table("Status Files", data["states"].items())
    if data["streams"]:
        page += table(
            "File Host Active_range",
            [(x["filename"], x["host"], x["span"]) for x in data["streams"]],
        )
    page += table(
        "Window Network_MB/s Completed_MB/s",
        [
            (label, f"{v['network_bps'] / 1e6:.3f}", f"{v['effective_bps'] / 1e6:.3f}")
            for label, v in zip(("5 min", "1 h", "24 h"), data["rates"].values(), strict=True)
        ],
    )
    page += table(
        "Model Experiment Status Files",
        [
            (*key, n)
            for key, n in Counter((r["model"], r["experiment"], r["state"]) for r in files).items()
        ],
    )
    page += table(
        "Host Status Files",
        [
            (*key, n)
            for key, n in Counter((r["host"], r["state"]) for r in files if r["host"]).items()
        ],
    )
    page += table(
        "File State Host MB_received MB_reused Error Retry_in",
        [
            (
                r["filename"],
                r["state"],
                r["host"] or "–",
                round((r["received"] + r["active"]) / 1e6, 2),
                round(r["reused"] / 1e6, 2),
                r["error"] or "–",
                f"{max(0, int(r['retry'] - time.time()))} s" if r["retry"] else "–",
            )
            for r in sorted(files, key=lambda x: x["state"] in ("VERIFIED", "COMPLETE"))
        ],
    )
    return page + "</html>"


def replay(root: Path, offset: int):
    log = journal_path(root).with_name("events.jsonl")
    events: list[dict] = []
    if not log.exists():
        return events, 0
    with log.open("rb") as stream:
        if offset > log.stat().st_size:
            offset = 0
        stream.seek(max(0, offset))
        for _ in range(200):
            line = stream.readline()
            if not line.endswith(b"\n"):
                break
            offset = stream.tell()
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events, offset


def snapshot(scope: Path | None, job_id: str, offset: int):
    jobs = [j for j in list_jobs() if scope is None or Path(j.output_dir).resolve() == scope]
    root = scope
    if job_id:
        job = next((j for j in jobs if j.job_id == job_id), None)
        if not job:
            raise ValueError("Job outside dashboard scope")
        root = Path(job.output_dir)
    result = dict(
        jobs=[j.model_dump(mode="json", exclude={"plan_path", "report_path"}) for j in jobs],
        events=[],
        offset=0,
        history=[],
        data=None,
    )
    if root and journal_path(root).is_file():
        result["data"] = diagnose(root)
        result["events"], result["offset"] = replay(root, offset)
        with _open(root) as db:
            result["history"] = [
                list(r)
                for r in db.execute(
                    "SELECT CAST(ts/10 AS INTEGER)*10,sum(received)/1e7 "
                    "FROM samples WHERE ts>? GROUP BY 1 ORDER BY 1",
                    (time.time() - 1800,),
                )
            ]
    return result


def dashboard_server(path: Path | None, port: int, token: str):
    scope = path.expanduser().resolve() if path else None

    output = scope or Path("cmip_data").resolve()
    plans: dict[str, str] = {}
    lock = Lock()
    options = {"concurrency", "segment_count", "segmented", "recovery_rounds", "keep_awake"}

    def preview(plan, key):
        data = plan.model_dump(
            mode="json",
            exclude={
                "globus_urls": True,
                "kerchunk_urls": True,
                "routes": True,
                "files": {"__all__": {"urls", "local_source_path"}},
            },
        )
        return dict(
            plan=data,
            plan_id=key,
            stage=plans.get(key, "review"),
            reason=plan.confirmation_reason() if plan.exceeds_limit else "",
        )

    def workspace(payload):
        action = payload.get("action")
        if not isinstance(action, str):
            raise ValueError("Expected an action")
        if action == "settings":
            config = operations.settings()
            values = payload.get("values")
            if values is not None:
                if not isinstance(values, dict) or not values.keys() <= options:
                    raise ValueError("Unsupported settings")
                config = DownloadConfig.model_validate(
                    {**config.model_dump(), **values}, strict=True
                )
                operations.save_settings(config)
            return dict(
                output=str(output), version=__version__, values=config.model_dump(include=options)
            )
        if action == "plan":
            fields = {
                "project",
                "source_id",
                "experiment_id",
                "variable_id",
                "frequency",
                "years",
                "variant_label",
                "grid_label",
                "table_id",
                "branding_suffix",
                "region",
                "one_member",
            }
            raw = payload.get("query")
            if (
                not isinstance(raw, dict)
                or not raw.keys() <= fields
                or not all(
                    isinstance(v, str) or (k == "one_member" and isinstance(v, bool))
                    for k, v in raw.items()
                )
            ):
                raise ValueError("Invalid search fields")
            if not isinstance(raw.get("one_member", False), bool):
                raise ValueError("Invalid member selection")
            query = Query.model_validate(raw)
            if not query.variable_id or not query.experiment_id:
                raise ValueError("Variable and experiment required")
            plan = CMIPClient().plan_sync(query, output, max_total_gb=10)
            key = operations.freeze(plan) if plan.files else None
            if key:
                with lock:
                    plans.setdefault(key, "review")
            return preview(plan, key)
        if action == "inspect":
            key = payload.get("plan_id")
            if not isinstance(key, str) or key not in plans:
                raise ValueError("Unknown plan")
            return preview(operations.saved(key)[0], key)
        if action in ("approve", "run"):
            key = payload.get("plan_id")
            with lock:
                if not isinstance(key, str) or key not in plans:
                    raise ValueError("Review the plan in this session first")
                plan, _ = operations.saved(key)
                if Path(plan.output_dir) != output or plan.warnings or not plan.disk_ok:
                    raise ValueError("Resolve plan warnings or disk space first")
                if not plan.files_to_download:
                    raise ValueError("No files to download")
                if action == "approve":
                    if plan.exceeds_limit and payload.get("confirm_large") is not True:
                        raise ValueError("confirmation_required")
                    if plans[key] != "review":
                        raise ValueError("Plan already approved or started")
                    operations.saved(key, approve=True, yes=payload.get("confirm_large") is True)
                    plans[key] = "approved"
                    return dict(approved=True)
                if plans[key] != "approved":
                    raise ValueError("Approval required")
                job = operations.run_saved(key)
                plans[key] = "started"
                return dict(job_id=job.job_id)
        root = output
        if payload.get("job"):
            if not isinstance(payload["job"], str):
                raise ValueError("Invalid job")
            root = Path(get_job(payload["job"]).output_dir).resolve()
            if scope and root != scope:
                raise ValueError("Job outside dashboard scope")
        if action == "verify":
            return verify_manifest(root).model_dump(mode="json")
        if action == "versions":
            return CMIPClient().audit_sync(root).model_dump(mode="json")
        if action == "science":
            data = scientific_audit(root)
            return dict(data=data, html=render(data) if "coverage" in data else None)
        if action == "report":
            data = report(root)
            return dict(data=data, html=render_report(data, "html"))
        if action == "snapshot":
            return dict(html=render(diagnose(root)))
        if action == "doctor":
            return asyncio.run(doctor(output))
        raise ValueError("Unknown action")

    class Handler(BaseHTTPRequestHandler):
        def send_body(self, data, code=200, kind="application/json"):
            body = (json.dumps(data) if kind == "application/json" else data).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; connect-src 'self'; script-src 'self'; "
                "style-src 'unsafe-inline'; frame-ancestors 'none'",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def handle_api(self, post):
            host = self.headers.get("Host", "")
            port = self.server.server_address[1]
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or self.headers.get(
                "Origin"
            ) not in (None, "http://" + host):
                self.send_error(403)
                return
            try:
                url = urlsplit(self.path)
                if not post and url.path in ("/", "/center.js"):
                    name, kind = (
                        ("center.html", "text/html")
                        if url.path == "/"
                        else ("center.js", "text/javascript")
                    )
                    self.send_body(
                        Path(__file__).with_name(name).read_text(encoding="utf8"), kind=kind
                    )
                    return
                if not secrets.compare_digest(
                    self.headers.get("X-Cmipget-Key", "").encode(), token.encode()
                ):
                    self.send_error(403)
                    return
                if not post and url.path == "/state":
                    query = parse_qs(url.query)
                    self.send_body(
                        snapshot(
                            scope, query.get("job", [""])[0], int(query.get("offset", ["0"])[0])
                        )
                    )
                    return
                if not post or url.path not in ("/control", "/workspace"):
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2048:
                    raise ValueError("Invalid request size")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("Expected JSON object")
                if url.path == "/workspace":
                    self.send_body(workspace(payload))
                    return
                if not all(isinstance(payload.get(k), str) for k in ("job", "action", "digest")):
                    raise ValueError("Invalid controls")
                job = get_job(payload["job"])
                if scope and Path(job.output_dir).resolve() != scope:
                    raise ValueError("Job outside dashboard scope")
                if payload["action"] == "audit":
                    self.send_body(scientific_audit(job.output_dir))
                else:
                    updated = control(job.job_id, payload["action"], digest=payload["digest"])
                    self.send_body(dict(job_id=updated.job_id, status=updated.status))
            except (
                ValueError,
                OSError,
                RuntimeError,
                sqlite3.Error,
                httpx.HTTPError,
                ImportError,
            ) as exc:
                self.send_body(dict(error=str(exc)), 400)

        def do_GET(self):
            self.handle_api(False)

        def do_POST(self):
            self.handle_api(True)

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(path: Path | None, port: int):
    token = secrets.token_urlsafe(32)
    with dashboard_server(path, port, token) as server:
        print(f"http://127.0.0.1:{port}/#{token}", flush=True)
        server.serve_forever()
