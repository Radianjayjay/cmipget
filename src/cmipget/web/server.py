"""Local workspace and offline transfer and scientific reports."""

from __future__ import annotations

import json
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


def dashboard_server(path: Path | None, port: int, token: str):
    scope = path.expanduser().resolve() if path else None

    workspace = make_workspace(scope)
    assets = static_assets()

    class Handler(BaseHTTPRequestHandler):
        server: ThreadingHTTPServer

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
                "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def handle_api(self, post):
            host = self.headers.get("Host", "")
            port = self.server.server_port
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or self.headers.get(
                "Origin"
            ) not in (None, "http://" + host):
                self.send_error(403)
                return
            try:
                url = urlsplit(self.path)
                if not post and url.path in assets:
                    body, kind = assets[url.path]
                    self.send_body(body, kind=kind)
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
                            scope,
                            query.get("job", [""])[0],
                            int(query.get("offset", ["0"])[0]),
                            int(query["page"][0]) if "page" in query else None,
                            query.get("revision", [""])[0],
                            home=query.get("home") == ["1"],
                            summary=query.get("summary") == ["1"],
                            advanced=query.get("advanced") != ["0"],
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
                    updated = control(
                        job.job_id,
                        payload["action"],
                        digest=payload["digest"],
                        limits=payload.get("limits"),
                    )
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
        print(f"http://127.0.0.1:{server.server_port}/#{token}", flush=True)
        server.serve_forever()
