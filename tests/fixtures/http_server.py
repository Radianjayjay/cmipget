from __future__ import annotations

import hashlib
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cmipget.models import (
    DatasetRecord,
    FileAsset,
)


class _RangeFixtureServer:
    def __init__(
        self,
        files: dict[str, bytes],
        *,
        slow_paths: set[str] | None = None,
        slow_range_paths: set[str] | None = None,
        ignore_range_paths: set[str] | None = None,
        corrupt_once_paths: set[str] | None = None,
    ) -> None:
        self.files = files
        self.slow_paths = slow_paths or set()
        self.slow_range_paths = slow_range_paths or set()
        self.ignore_range_paths = ignore_range_paths or set()
        self.corrupt_once_paths = set(corrupt_once_paths or set())
        self.requests: list[tuple[str, str | None]] = []
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                rng = self.headers.get("Range")
                server_ref.requests.append((self.path, rng))
                if self.path not in server_ref.files:
                    self.send_response(404)
                    self.end_headers()
                    return

                data = server_ref.files[self.path]
                total = len(data)
                if self.path in server_ref.slow_paths:
                    self.send_response(200)
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    try:
                        for i in range(0, total, 1024):
                            self.wfile.write(data[i : i + 1024])
                            self.wfile.flush()
                            time.sleep(0.05)
                    except OSError:
                        return
                    return

                if self.path in server_ref.corrupt_once_paths:
                    server_ref.corrupt_once_paths.remove(self.path)
                    data = b"X" * total

                if rng and self.path not in server_ref.ignore_range_paths:
                    m = re.match(r"bytes=(\d+)-(\d*)$", rng)
                    if not m:
                        self.send_response(416)
                        self.end_headers()
                        return
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else total - 1
                    if start >= total or end >= total or start > end:
                        self.send_response(416)
                        self.end_headers()
                        return
                    slice_bytes = data[start : end + 1]
                    # Deliberately omit Accept-Ranges just like live ESGF servers.
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(slice_bytes)))
                    self.end_headers()
                    if self.path in server_ref.slow_range_paths and len(slice_bytes) > 64:
                        try:
                            self.wfile.write(slice_bytes[:64])
                            self.wfile.flush()
                            time.sleep(0.35)
                            self.wfile.write(slice_bytes[64:])
                        except OSError:
                            return
                        return
                    self.wfile.write(slice_bytes)
                    return

                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _RangeFixtureServer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _make_dataset(
    url: str, data: bytes, filename: str, alt: list[str] | None = None
) -> DatasetRecord:
    sha = hashlib.sha256(data).hexdigest()
    return DatasetRecord(
        id="MIP-DRS7.CMIP7.CMIP.Test.M1.historical.r1i1p1f1.glb.mon.tas.tavg-h2m-hxy-u.gn.v20260101",
        project="cmip7",
        source_id="M1",
        experiment_id="historical",
        variable_id="tas",
        frequency="mon",
        variant_label="r1i1p1f1",
        files=[
            FileAsset(
                filename=filename,
                href=url,
                alternate_urls=alt or [],
                size_bytes=len(data),
                sha256=sha,
                local_path=f"MIP-DRS7/CMIP7/CMIP/Test/M1/historical/r1i1p1f1/glb/mon/tas/gn/{filename}",
                start_year=2000,
                end_year=2014,
            )
        ],
        globus_url="https://app.globus.org/file-manager?origin_id=test",
    )
