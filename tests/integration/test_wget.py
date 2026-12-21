import os
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from cmipget import export_plan
from tests.fixtures.plans import DATA, plan


@pytest.mark.skipif(
    not shutil.which("wget") or not shutil.which("bash"), reason="needs wget and bash"
)
@pytest.mark.parametrize(
    "checksum,short", [(True, False), (False, False), (False, True), (True, True)]
)
def test_wget_ignored_range(tmp_path, checksum, short):
    requests = []

    class NoRanges(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.headers.get("Range"))
            payload = DATA[:-1] if short else DATA
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), NoRanges) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            root = tmp_path / "sample ' data"
            root.mkdir()
            p = plan(root)
            f = p.files[0]
            f.urls = [f"http://127.0.0.1:{server.server_port}/test.nc"]
            if not checksum:
                f.sha256 = None
            dest = root / "0.nc"
            dest.write_bytes(b"previous")
            part = root / "0.nc.part"
            part.write_bytes(b"bad")
            result = subprocess.run(
                ["bash"], input=export_plan(p, "wget"), text=True, capture_output=True, timeout=10
            )
            assert (result.returncode != 0) == short, result.stderr
            assert dest.read_bytes() == (b"previous" if short else DATA)
            if not checksum:
                assert requests == [None] and part.read_bytes() == b"bad"
            assert not list(root.glob("*.part.*"))
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_wget_batches_are_executable_and_private(tmp_path):
    from pathlib import Path

    p = plan(tmp_path, 2)
    paths = export_plan(p, "wget", tmp_path / "batch.sh", batch_size=1).splitlines()
    assert len(paths) == 2
    for name in paths:
        assert Path(name).stat().st_mode & 0o777 == 0o700
    with pytest.raises(ValueError, match="already exists"):
        export_plan(p, "wget", tmp_path / "batch.sh", batch_size=1)
