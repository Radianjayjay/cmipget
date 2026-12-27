"""Local workspace and offline transfer and scientific reports."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from cmipget.jobs.manager import control, get_job
from cmipget.validation.science import scientific_audit
from cmipget.web.api import make_workspace, snapshot
from cmipget.web.assets import static_assets

_CSP = (
    "default-src 'none'; connect-src 'self'; script-src 'self'; "
    "style-src 'self'; img-src data:; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
_ERRORS = (ValueError, OSError, RuntimeError, sqlite3.Error, httpx.HTTPError, ImportError)


class _DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def dashboard_server(path: Path | None, port: int, token: str):
    scope = path.expanduser().resolve() if path else None
    workspace, assets, token_bytes = make_workspace(scope), static_assets(), token.encode()

    class Handler(BaseHTTPRequestHandler):
        server: ThreadingHTTPServer
        timeout = 15

        def version_string(self) -> str:
            return "cmipget"

        def send_body(self, data, code=200, kind="application/json"):
            if getattr(self, "_responded", False):
                return
            self._responded = True
            body = (json.dumps(data) if kind == "application/json" else data).encode()
            self.send_response(code)
            for k, v in (
                ("Content-Type", f"{kind}; charset=utf-8"), ("Cache-Control", "no-store"),
                ("Referrer-Policy", "no-referrer"), ("X-Content-Type-Options", "nosniff"),
                ("Content-Security-Policy", _CSP), ("Content-Length", str(len(body))),
            ):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def handle_api(self, post: bool):
            host, srv_port = self.headers.get("Host", ""), self.server.server_port
            allowed = (f"127.0.0.1:{srv_port}", f"localhost:{srv_port}")
            if host not in allowed or self.headers.get("Origin") not in (None, f"http://{host}"):
                return self.send_body(dict(error="Forbidden"), 403)
            try:
                url = urlsplit(self.path)
                if not post and url.path in assets:
                    return self.send_body(assets[url.path][0], kind=assets[url.path][1])
                key = self.headers.get("X-Cmipget-Key", "").encode()
                if not secrets.compare_digest(key, token_bytes):
                    return self.send_body(dict(error="Forbidden"), 403)
                if not post and url.path == "/state":
                    q = parse_qs(url.query)
                    pg = int(q["page"][0]) if "page" in q else None
                    return self.send_body(snapshot(
                        scope, q.get("job", [""])[0], int(q.get("offset", ["0"])[0]),
                        pg, q.get("revision", [""])[0], home=q.get("home") == ["1"],
                        summary=q.get("summary") == ["1"], advanced=q.get("advanced") != ["0"],
                    ))
                if not post or url.path not in ("/control", "/workspace"):
                    return self.send_body(dict(error="Not found"), 404)
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 32768:
                    raise ValueError("Invalid request size")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("Expected JSON object")
                if url.path == "/workspace":
                    return self.send_body(workspace(payload))
                if not all(isinstance(payload.get(k), str) for k in ("job", "action", "digest")):
                    raise ValueError("Invalid controls")
                job = get_job(payload["job"])
                if scope and Path(job.output_dir).resolve() != scope:
                    raise ValueError("Job outside dashboard scope")
                if payload["action"] == "audit":
                    return self.send_body(scientific_audit(job.output_dir))
                u = control(job.job_id, payload["action"], digest=payload["digest"],
                            limits=payload.get("limits"))
                self.send_body(dict(job_id=u.job_id, status=u.status))
            except _ERRORS as exc:
                self.send_body(dict(error=str(exc)), 400)
            except Exception as exc:
                self.send_body(dict(error=f"Internal error: {type(exc).__name__}"), 500)

        def do_GET(self): self.handle_api(False)
        def do_POST(self): self.handle_api(True)
        def log_message(self, *args): pass

    return _DashboardHTTPServer(("127.0.0.1", port), Handler)


def serve(path: Path | None, port: int):
    token = secrets.token_urlsafe(32)
    with dashboard_server(path, port, token) as server:
        p = server.server_port
        print(f"http://127.0.0.1:{p}/#{token}", flush=True)
        if os.environ.get("SSH_CONNECTION"):
            print(f"# SSH tunnel hint: ssh -N -L {p}:127.0.0.1:{p} <host>", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
