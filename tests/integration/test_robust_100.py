"""Regression and feature tests for cmipget 1.0.0 robustness & citation/repro upgrades."""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import threading
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from cmipget.cli import app
from cmipget.client import CMIPClient
from cmipget.core.security import is_safe_http_url, origin_str, resolve_public_ips
from cmipget.discovery.nodes import (
    _SafeNetworkBackend,
    build_pinned_client_kwargs,
    guard_event_hooks,
)
from cmipget.models import (
    DatasetRecord,
    DownloadConfig,
    DownloadPlan,
    FileAsset,
    PlannedFile,
    Query,
    SearchResult,
)
from cmipget.output.citation import (
    build_citations,
    export_lockfile,
    render_citations,
    reproduce_from_lockfile,
)
from cmipget.output.postprocess import validate_netcdf_file
from cmipget.planning.layout import resolve_dest_path
from cmipget.planning.planner import build_plan
from cmipget.transfer.health import HostHealthTracker
from cmipget.transfer.http import _save_etag
from cmipget.transfer.mirrors import MirrorRule
from cmipget.transfer.ranges import RangeFile
from cmipget.transfer.scheduler import _allowed_private_origins, download_plan
from cmipget.validation.reconcile import reconcile
from cmipget.validation.verify import _cmip_meta
from cmipget.web.assets import static_assets
from cmipget.web.server import _CSP, dashboard_server


async def test_security_multicast_nat64_ipv6_env_proxy_and_scheme_flip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Multicast, NAT64 embedded private IP, empty dot host, and embedded creds blocked
    assert is_safe_http_url("http://224.0.0.1/a.nc") is False
    assert is_safe_http_url("http://[64:ff9b::169.254.169.254]/a.nc") is False
    assert is_safe_http_url("http://./a.nc") is False
    assert is_safe_http_url("https://user:pass@mirror.local/a.nc", allow_private=True) is False
    assert origin_str("http://[::1]:8080/a.nc") == "http://[::1]:8080"

    # 2. Multi-IP Happy Eyeballs fallback in _SafeNetworkBackend
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda _h, _p, type=0: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ],
    )
    # Two valid global IPs (IPv6 first, IPv4 fallback)
    v6 = "2606:2800:220:1:248:1893:25c8:1946"
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda _h, _p, type=0: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (v6, 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ],
    )
    ips = resolve_public_ips("example.org", 443)
    assert len(ips) == 2

    tried: list[str] = []

    class _FallbackBackend:
        async def connect_tcp(self, host, port, **_kw):
            tried.append(host)
            if ":" in host:
                raise OSError("IPv6 unreachable")
            return "connected-v4"

    backend = _SafeNetworkBackend(_FallbackBackend())
    assert await backend.connect_tcp("example.org", 443) == "connected-v4"
    assert tried == ["2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34"]

    # 3. Env proxy respected when proxy=None
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    kw = build_pinned_client_kwargs(None)
    assert "mounts" in kw and any("https" in k for k in kw["mounts"])

    # 4. Scheme-mismatch SSRF bypass blocked
    def _redir(req: httpx.Request) -> httpx.Response:
        if req.url.host == "public.example":
            return httpx.Response(302, headers={"Location": "https://mirror.local:8443/secret"})
        return httpx.Response(200, content=b"leaked")

    hooks = guard_event_hooks(("http://mirror.local:8443",), has_proxy=False)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redir), follow_redirects=True, event_hooks=hooks
    ) as client:
        with pytest.raises(ValueError, match="Refusing redirect"):
            await client.get("https://public.example/a.nc")

    # 5. DNS-named private HTTP mirror is NOT upgraded to port 443
    q = Query(project="cmip7", variable_id=["tas"])
    ds = DatasetRecord(
        id="ds1",
        project="cmip7",
        source_id="M",
        experiment_id="historical",
        variable_id="tas",
        files=[FileAsset(filename="a.nc", href="https://esgf.org/thredds/fileServer/a.nc")],
    )
    p = build_plan(
        q,
        SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
        tmp_path,
        mirrors=[
            MirrorRule(
                match_prefix="https://esgf.org/thredds/fileServer",
                replace_prefix="http://mirror.internal/cmip",
            )
        ],
    )
    assert p.files[0].urls[0] == "http://mirror.internal/cmip/a.nc"
    assert "https://mirror.internal/cmip/a.nc" not in p.files[0].urls

    # 6. Cloud metadata IP is NEVER auto-whitelisted by _allowed_private_origins
    p.files[0].urls.append("http://169.254.169.254/latest/a.nc")
    assert "http://169.254.169.254:80" not in _allowed_private_origins(p)


def test_layout_drs_blocks_manifest_clobber_and_cmip7_filename_parse(tmp_path: Path) -> None:
    ds = DatasetRecord(
        id="ds", project="cmip7", source_id="M", experiment_id="h", variable_id="tas"
    )
    bad = FileAsset(filename="a.nc", href="https://esgf.org/a.nc", local_path="manifest.json")
    with pytest.raises(ValueError, match="Unsafe DRS path"):
        resolve_dest_path(tmp_path, "drs", ds, bad)

    fn7 = "tas_tavg-h2m-hxy-u_mon_glb_gn_ACCESS-ESM1-6_historical_r1i1p1f1_200001-201412.nc"
    meta7 = _cmip_meta(fn7)
    assert meta7 == ("tas", None, "ACCESS-ESM1-6", "historical", "r1i1p1f1", "gn")


def test_validate_netcdf_classifies_runtime_and_index_errors_as_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "broken.nc"
    f.write_bytes(b"not-a-netcdf")

    class _FakeNC:
        @staticmethod
        def Dataset(_p, mode="r"):
            raise RuntimeError("NetCDF: HDF error")

    def _imp(name: str):
        if name == "netCDF4":
            return _FakeNC
        raise ImportError(name)

    monkeypatch.setattr("importlib.import_module", _imp)
    res = validate_netcdf_file(f, "tas")
    assert res.status == "corrupt"


async def test_health_lock_weak_etag_permanent_404_and_rangefile_st_dev(tmp_path: Path) -> None:
    # 1. HostHealthTracker concurrent save + mutate does not raise RuntimeError
    tr = HostHealthTracker(persist_path=tmp_path / "stats.json")
    errs: list[Exception] = []

    def writer() -> None:
        try:
            for i in range(40):
                tr.record_success(f"https://h{i}.example.org/a.nc", 1000, 1.0)
                tr.save()
        except Exception as exc:
            errs.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs

    # 2. Weak ETag rejected in _save_etag
    cache: dict[str, str] = {}
    _save_etag(cache, "https://h.example/a.nc", {"etag": 'W/"weak-1"'})
    assert "https://h.example/a.nc" not in cache
    _save_etag(cache, "https://h.example/a.nc", {"etag": '"strong-1"'})
    assert cache["https://h.example/a.nc"] == '"strong-1"'

    # 3. Permanent HTTP 404 does not burn recovery_rounds
    payload = b"hello"
    sha = hashlib.sha256(payload).hexdigest()
    p = DownloadPlan(
        query=Query(project="cmip6"),
        output_dir=str(tmp_path),
        layout="flat",
        total_files=1,
        files_to_download=1,
        files_skipped=0,
        total_bytes=len(payload),
        bytes_to_download=len(payload),
        free_disk_bytes=10**9,
        disk_ok=True,
        exceeds_limit=False,
        files=[
            PlannedFile(
                dataset_id="d1",
                project="cmip6",
                filename="x.nc",
                dest_path=str(tmp_path / "x.nc"),
                size_bytes=len(payload),
                sha256=sha,
                urls=["https://node.example.org/x.nc"],
            )
        ],
    )
    cfg = DownloadConfig(
        max_retries=0, recovery_rounds=5, solr_fallback=False, fallback_node_lookup=False
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(404))
    ) as client:
        rep = await download_plan(p, cfg, http_client=client)
    assert rep.failed == 1 and rep.retry_waits == 0

    # 4. RangeFile tolerates dynamic NFS/Lustre st_dev change when st_ino matches
    dest = tmp_path / "r.nc"
    with RangeFile(dest, 1024, "a" * 64, 2) as rf:
        rf.save(0, 128)
        old_hdr = rf.header.decode()
    parts = old_hdr.strip().split(" ")
    parts[6] = str(int(parts[6]) + 99999)  # simulate changed st_dev across HPC node
    new_hdr = (" ".join(parts) + "\n").encode()
    raw = (tmp_path / "r.nc.part.ranges.map").read_bytes()
    (tmp_path / "r.nc.part.ranges.map").write_bytes(new_hdr + raw[len(old_hdr) :])
    with RangeFile(dest, 1024, "a" * 64, 2) as rf2:
        assert rf2.offset(0, 512) == 128


def test_reconcile_flat_mcp_plan_and_local_pool(tmp_path: Path) -> None:
    pool = tmp_path / "pool"
    out = tmp_path / "out"
    pool.mkdir()
    out.mkdir()
    data = b"verified-data"
    sha = hashlib.sha256(data).hexdigest()
    pfile = pool / "a.nc"
    pfile.write_bytes(data)
    (out / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    str(pfile): {
                        "filename": "a.nc",
                        "sha256": sha,
                        "size_bytes": len(data),
                        "source": "local_pool",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    flat_plan = {
        "plan_id": "a" * 64,
        "query": {"project": "cmip7"},
        "output_dir": str(out),
        "layout": "flat",
        "total_files": 1,
        "files_to_download": 0,
        "files_skipped": 1,
        "total_bytes": len(data),
        "bytes_to_download": 0,
        "free_disk_bytes": 10**9,
        "disk_ok": True,
        "exceeds_limit": False,
        "files": [
            {
                "dataset_id": "d1",
                "project": "cmip7",
                "filename": "a.nc",
                "dest_path": str(out / "a.nc"),
                "urls": ["https://esgf.org/a.nc"],
                "size_bytes": len(data),
                "sha256": sha,
                "status": "skip_local",
                "local_source_path": str(pfile),
            }
        ],
    }
    plan_file = tmp_path / "frozen_mcp_plan.json"
    plan_file.write_text(json.dumps(flat_plan), encoding="utf-8")
    res = reconcile([out], [plan_file])
    assert res["status"] == "ok" and res["verified"] == 1


async def test_cite_lockfile_reproduce_jupyter_sync_and_web_hardening(tmp_path: Path) -> None:
    # 1. Deterministic lockfile & citations (Markdown, BibTeX, CSV, JSON)
    d1 = tmp_path / "dir_a"
    d2 = tmp_path / "dir_b"
    d1.mkdir()
    d2.mkdir()
    payload = b"netcdf-bytes"
    sha = hashlib.sha256(payload).hexdigest()
    ds_id = "CMIP6.CMIP.CSIRO-ARCCSS.ACCESS-CM2.historical.r1i1p1f1.Amon.tas.gn.v20191108"
    manifest_entry = {
        "filename": "tas_Amon_ACCESS-CM2_historical_r1i1p1f1_gn_200001-201412.nc",
        "dataset_id": ds_id,
        "project": "cmip6",
        "source_id": "ACCESS-CM2",
        "experiment_id": "historical",
        "variable_id": "tas",
        "member": "r1i1p1f1",
        "grid": "gn",
        "dataset_version": "v20191108",
        "pid": "hdl:21.14100/abc-123",
        "size_bytes": len(payload),
        "sha256": sha,
    }
    for d in (d1, d2):
        (d / "manifest.json").write_text(
            json.dumps({"version": 1, "files": {manifest_entry["filename"]: manifest_entry}}),
            encoding="utf-8",
        )
    lock_a = export_lockfile(d1, output_path=tmp_path / "cmipget.lock")
    lock_b = export_lockfile(d2)
    assert lock_a["lock_sha256"] == lock_b["lock_sha256"]

    cites = build_citations(tmp_path / "cmipget.lock")
    assert cites["datasets"][0]["handle_url"] == "https://hdl.handle.net/21.14100/abc-123"
    bib = render_citations(cites, "bibtex")
    assert "@software{cmipget," in bib and "https://hdl.handle.net/21.14100/abc-123" in bib
    md = render_citations(cites, "markdown")
    assert "ACCESS-CM2" in md and "hdl.handle.net" in md
    assert "ACCESS-CM2" in render_citations(cites, "csv")

    # CLI cite works end-to-end
    runner = CliRunner()
    r_cite = runner.invoke(app, ["cite", str(d1), "--format", "bibtex", "--json"])
    assert r_cite.exit_code == 0, r_cite.output
    assert json.loads(r_cite.output)["total_datasets"] == 1

    # 2. Reproduce from lockfile against mocked STAC client
    class _FakeStac:
        proxy = None

        def _iter_nodes(self, _proj):
            return [("west", "https://discovery.west.esgf.io", "cmip6")]

        async def _request_json(self, _m, _u):
            return {
                "id": manifest_entry["dataset_id"],
                "properties": {
                    "latest": False,
                    "retracted": False,
                    "version": "v20191108",
                    "cmip6:source_id": "ACCESS-CM2",
                    "cmip6:experiment_id": "historical",
                    "cmip6:variable_id": "tas",
                    "cmip6:variant_label": "r1i1p1f1",
                    "cmip6:grid_label": "gn",
                },
                "assets": {
                    manifest_entry["filename"]: {
                        "href": f"https://esgf.ceda.ac.uk/{manifest_entry['filename']}",
                        "file:size": len(payload),
                        "file:checksum": "1220" + sha,
                    }
                },
            }

        async def lookup_replica_urls(self, *_a, **_kw):
            return []

    rep_plan = await reproduce_from_lockfile(
        tmp_path / "cmipget.lock", tmp_path / "repro_out", stac_client=_FakeStac()  # type: ignore[arg-type]
    )
    assert rep_plan.files_to_download == 1
    assert rep_plan.files[0].sha256 == sha
    assert any("superseded" in n.lower() for n in rep_plan.notices)

    # 3. Jupyter-safe _run_sync works inside an already-running event loop!
    assert asyncio.get_running_loop() is not None
    val = CMIPClient()._run_sync(lambda _c: asyncio.sleep(0, result="jupyter-ok"))
    assert val == "jupyter-ok"

    # 4. Web server hardening & live /center.js strict mode
    assert "style-src 'self'" in _CSP and "'unsafe-inline'" not in _CSP
    js_live = static_assets()["/center.js"][0]
    assert js_live.startswith('(() => {\n"use strict";\n')

    with dashboard_server(tmp_path, 0, "secret-token") as srv:
        assert srv.daemon_threads is True
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{srv.server_port}", trust_env=False
            ) as http:
                r403 = await http.get("/state")
                assert r403.status_code == 403
                assert r403.json()["error"] == "Forbidden"
                assert "Content-Security-Policy" in r403.headers
                assert r403.headers.get("Server") == "cmipget"
        finally:
            srv.shutdown()


def test_scientific_audit_subdaily_cmip7_branding_5digit_year_and_hm(
    tmp_path: Path,
) -> None:
    nc = pytest.importorskip("netCDF4")
    from cmipget.validation.science import scientific_audit

    def _make_nc(name: str, *, freq: str, times, cal: str, branding: str, hm: bool = False) -> Path:
        p = tmp_path / name
        with nc.Dataset(p, "w") as ds:
            ds.source_id = "ACCESS-ESM1-6"
            ds.experiment_id = "piControl"
            ds.variant_label = "r1i1p1f1"
            ds.grid_label = "gn"
            ds.variable_id = "tas"
            ds.frequency = freq
            ds.branding_suffix = branding
            ds.createDimension("time", len(times))
            t = ds.createVariable("time", "f8", ("time",))
            t.units = "days since 1999-01-01 00:00:00" if freq == "6hr" else "days since 0001-01-01"
            t.calendar = cal
            t[:] = times
            if hm:
                v = ds.createVariable("tas", "f4", ("time",))
                v[:] = [288.0] * len(times)
            else:
                ds.createDimension("lat", 2)
                ds.createDimension("lon", 2)
                lat = ds.createVariable("lat", "f4", ("lat",))
                lon = ds.createVariable("lon", "f4", ("lon",))
                lat[:] = [0.0, 10.0]
                lon[:] = [0.0, 10.0]
                v = ds.createVariable("tas", "f4", ("time", "lat", "lon"))
                v[:] = 288.0
            v.units = "K"
        return p

    f1 = _make_nc(
        "a_6hr.nc",
        freq="6hr",
        times=[0.0, 0.25, 0.5, 0.75],
        cal="standard",
        branding="tavg-h2m-hxy-u",
    )
    f2 = _make_nc(
        "b_hm.nc",
        freq="yr",
        times=[365 * 9999, 365 * 10000],
        cal="noleap",
        branding="tavg-h2m-hm-u",
        hm=True,
    )
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    f1.name: {
                        "filename": f1.name,
                        "variable_id": "tas",
                        "branding_suffix": "tavg-h2m-hxy-u",
                    },
                    f2.name: {
                        "filename": f2.name,
                        "variable_id": "tas",
                        "branding_suffix": "tavg-h2m-hm-u",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    aud = scientific_audit(tmp_path)
    assert aud["status"] == "ok", aud


async def test_mcp_context_budget_and_allowed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cmipget.mcp.tools import export_download_list, generate_citations, verify_local_files

    d = tmp_path / "allowed"
    d.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (d / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    "a.nc": {"filename": "a.nc", "size_bytes": 10},
                    "b.nc": {"filename": "b.nc", "size_bytes": 10},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CMIPGET_ALLOWED_ROOTS", str(d))
    ver = await verify_local_files(str(d), summary_only=True)
    assert ver["results"] == [] and ver["results_omitted"] == 2
    ver_cap = await verify_local_files(str(d), issues_only=True, max_items=1)
    assert len(ver_cap["results"]) == 1 and ver_cap["results_omitted"] == 1

    with pytest.raises(Exception, match="CMIPGET_ALLOWED_ROOTS"):
        await verify_local_files(str(outside))

    cite_res = await generate_citations(str(d), fmt="bibtex", lock_output=str(d / "cmipget.lock"))
    assert Path(cite_res["lock_file"]).is_file() and "@software{cmipget," in cite_res["rendered"]

    # export_download_list refuses overwrite by default
    out_txt = d / "existing.txt"
    out_txt.write_text("keep", encoding="utf-8")
    with pytest.raises(Exception, match="already exists"):
        await export_download_list(output_dir=str(d), output_file=str(out_txt), variable_id=["tas"])
    assert out_txt.read_text(encoding="utf-8") == "keep"

    # local_roots cannot bypass CMIPGET_ALLOWED_ROOTS
    with pytest.raises(Exception, match="CMIPGET_ALLOWED_ROOTS"):
        await verify_local_files(str(d), local_roots=[str(outside)])

    # empty-after-split CMIPGET_ALLOWED_ROOTS fails closed
    monkeypatch.setenv("CMIPGET_ALLOWED_ROOTS", ":::")
    with pytest.raises(Exception, match="no usable roots"):
        await verify_local_files(str(d))


def test_review_regressions_report_missing_lockfile_tamper_and_cli_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from cmipget.cli import app
    from cmipget.models import DownloadPlan, PlannedFile, Query
    from cmipget.operations import freeze
    from cmipget.output.citation import build_citations, export_lockfile
    from cmipget.output.report import report

    # 1. Plan-scoped report with a missing manifest file must not raise Ambiguous filename
    out = tmp_path / "rep_out"
    out.mkdir()
    present = out / "ok.nc"
    data = b"hello-cmip"
    present.write_bytes(data)
    sha_ok = hashlib.sha256(data).hexdigest()
    sha_miss = "b" * 64
    (out / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    "ok.nc": {"filename": "ok.nc", "sha256": sha_ok, "size_bytes": len(data)},
                    "gone.nc": {"filename": "gone.nc", "sha256": sha_miss, "size_bytes": 10},
                },
            }
        ),
        encoding="utf-8",
    )
    plan = DownloadPlan(
        query=Query(project="cmip6"),
        output_dir=str(out),
        layout="flat",
        total_files=2,
        files_to_download=2,
        files_skipped=0,
        total_bytes=len(data) + 10,
        bytes_to_download=len(data) + 10,
        free_disk_bytes=10**9,
        disk_ok=True,
        exceeds_limit=False,
        files=[
            PlannedFile(
                dataset_id="ds1",
                project="cmip6",
                filename="ok.nc",
                dest_path=str(present),
                urls=["https://node.example.org/ok.nc"],
                size_bytes=len(data),
                sha256=sha_ok,
                status="download",
            ),
            PlannedFile(
                dataset_id="ds1",
                project="cmip6",
                filename="gone.nc",
                dest_path=str(out / "gone.nc"),
                urls=["https://node.example.org/gone.nc"],
                size_bytes=10,
                sha256=sha_miss,
                status="download",
            ),
        ],
    )
    monkeypatch.setenv("CMIPGET_JOBS_DIR", str(tmp_path / "jobs"))
    pid = freeze(plan)
    rep = report(out, pid)
    assert rep["summary"]["missing"] == ["gone.nc"]
    assert rep["summary"]["verified"] == 1

    # 2. Tampered lockfile passed to build_citations must fail integrity check
    lock_p = tmp_path / "tampered.lock"
    export_lockfile(out, output_path=lock_p)
    doc = json.loads(lock_p.read_text(encoding="utf-8"))
    doc["datasets"][0]["files"][0]["sha256"] = "0" * 64
    lock_p.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="integrity check failed"):
        build_citations(lock_p)

    # 3. `cmipget jobs priority <id> --json` without level returns JSON error + exit 1
    res = CliRunner().invoke(app, ["jobs", "priority", "nonexistent", "--json"])
    assert res.exit_code == 1
    assert json.loads(res.stdout)["status"] == "error"

    # 4. TUN fake-IP (198.18.0.0/15): blocked by default with hint, opt-in via CMIPGET_ALLOW_FAKE_IP
    from cmipget.core import security as sec

    fake_info = [(sec.socket.AF_INET, sec.socket.SOCK_STREAM, 6, "", ("198.18.0.35", 443))]
    monkeypatch.setattr(sec.socket, "getaddrinfo", lambda *_a, **_kw: fake_info)
    monkeypatch.delenv("CMIPGET_ALLOW_FAKE_IP", raising=False)
    with pytest.raises(ValueError, match="CMIPGET_ALLOW_FAKE_IP"):
        sec.resolve_public_ips("discovery.west.esgf.io")
    monkeypatch.setenv("CMIPGET_ALLOW_FAKE_IP", "1")
    assert sec.resolve_public_ips("discovery.west.esgf.io") == ["198.18.0.35"]
    with pytest.raises(ValueError, match="non-global"):
        sec.resolve_public_ips("198.18.0.35")


async def test_final_review_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cmipget.discovery import stac as stac_mod
    from cmipget.models import DatasetRecord, FileAsset
    from cmipget.output import citation as cite_mod

    # 1. Frozen plan wrapper JSON (`cmipget plan create --json`) is accepted by build_citations
    out = tmp_path / "frozen_out"
    out.mkdir()
    wrapped = {
        "plan_id": "a" * 64,
        "approved": False,
        "plan": DownloadPlan(
            query=Query(project="cmip7"),
            output_dir=str(out),
            layout="compact",
            total_files=1,
            files_to_download=1,
            files_skipped=0,
            total_bytes=12,
            bytes_to_download=12,
            free_disk_bytes=10**9,
            disk_ok=True,
            exceeds_limit=False,
            files=[
                PlannedFile(
                    dataset_id="CMIP7.CMIP.ACCESS.ACCESS-ESM1-6.historical.r1i1p1f1.v20260101",
                    project="cmip7",
                    filename="tas_200001-201412.nc",
                    dest_path=str(out / "tas_200001-201412.nc"),
                    urls=["https://esgf.example.org/tas_200001-201412.nc"],
                    size_bytes=12,
                    sha256="c" * 64,
                    pid="hdl:21.14100/bad}brace",
                    status="download",
                )
            ],
        ).model_dump(mode="json"),
    }
    wrapped_p = tmp_path / "frozen.json"
    wrapped_p.write_text(json.dumps(wrapped), encoding="utf-8")
    cites = build_citations(wrapped_p)
    assert cites["total_datasets"] == 1
    # 2. Malformed PID with braces must be rejected from handle_url
    assert cites["datasets"][0]["handle_url"] == ""

    # 3. Missing or blank lock_sha256 must fail load_lockfile
    lock_p = tmp_path / "no_sha.lock"
    export_lockfile(wrapped_p, output_path=lock_p)
    doc = json.loads(lock_p.read_text(encoding="utf-8"))
    doc.pop("lock_sha256")
    lock_p.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="missing lock_sha256"):
        cite_mod.load_lockfile(lock_p)

    # 4. reproduce_from_lockfile tags Solr fallback after STAC conflict as source="solr"
    #    and rejects non-int size_bytes
    good_sha = "d" * 64
    ds_id = "CMIP6.CMIP.CSIRO.ACCESS-CM2.historical.r1i1p1f1.Amon.tas.gn.v20191108"
    fn = "tas_Amon_ACCESS-CM2_historical_r1i1p1f1_gn_200001-201412.nc"
    ds_entry = [
        {
            "dataset_id": ds_id,
            "project": "cmip6",
            "source_id": "ACCESS-CM2",
            "experiment_id": "historical",
            "variable_id": "tas",
            "member": "r1i1p1f1",
            "grid": "gn",
            "version": "v20191108",
            "pid": None,
            "handle_url": None,
            "files": [
                {"filename": fn, "rel_path": fn, "size_bytes": 100, "sha256": good_sha}
            ],
        }
    ]
    valid_lock = tmp_path / "conflict.lock"
    valid_lock.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "layout": "flat",
                "lock_sha256": cite_mod._lock_digest(1, "flat", ds_entry),
                "datasets": ds_entry,
            }
        ),
        encoding="utf-8",
    )

    class _ConflictStac:
        proxy = None

        def _iter_nodes(self, _proj):
            return [("west", "https://discovery.west.esgf.io", "cmip6")]

        def _get_client(self):
            return None

        async def _request_json(self, _m, _u):
            return {
                "id": ds_id,
                "properties": {"latest": True, "retracted": False},
                "assets": {
                    fn: {
                        "href": f"https://stac.example.org/{fn}",
                        "file:size": 100,
                        "file:checksum": "1220" + ("e" * 64),
                    }
                },
            }

        async def lookup_replica_urls(self, *_a, **_kw):
            return []

    async def _fake_solr(*_a, **_kw):
        return [f"https://solr.example.org/{fn}"]

    monkeypatch.setattr(cite_mod, "lookup_solr_replicas", _fake_solr)
    rep = await reproduce_from_lockfile(
        valid_lock, tmp_path / "repro_solr", stac_client=_ConflictStac()  # type: ignore[arg-type]
    )
    assert rep.files[0].source == "solr"
    assert rep.files[0].urls == [f"https://solr.example.org/{fn}"]

    bad_sz_entry = json.loads(json.dumps(ds_entry))
    bad_sz_entry[0]["files"][0]["size_bytes"] = True
    bad_lock = tmp_path / "bad_sz.lock"
    bad_lock.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "layout": "flat",
                "lock_sha256": cite_mod._lock_digest(1, "flat", bad_sz_entry),
                "datasets": bad_sz_entry,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid size_bytes"):
        await reproduce_from_lockfile(
            bad_lock, tmp_path / "repro_bad", stac_client=_ConflictStac()  # type: ignore[arg-type]
        )

    # 5. Wider --years re-fetch preserves already-merged Solr datasets
    client = stac_mod.ESGFStacClient()
    stac_calls: list[int] = []

    def _feat(idx: int, yr_s: str, yr_e: str) -> dict:
        return {
            "id": f"CMIP6.CMIP.M{idx}.historical.r1i1p1f1.Amon.tas.gn.v1",
            "properties": {"cmip6:source_id": f"M{idx}", "cmip6:variable_id": "tas"},
            "assets": {
                f"tas_Amon_M{idx}_historical_r1i1p1f1_gn_{yr_s}01-{yr_e}12.nc": {
                    "href": f"https://esgf.example.org/m{idx}.nc",
                    "file:size": 10,
                }
            },
        }

    async def _fake_raw(_proj, _q, *, max_items: int):
        stac_calls.append(max_items)
        if len(stac_calls) == 1:
            return [_feat(1, "1850", "1860")], 300, "west"
        return [_feat(1, "1850", "1860"), _feat(2, "2000", "2014")], 300, "west"

    async def _fake_solr_ds(*_a, **_kw):
        rec = DatasetRecord(
            id="CMIP6.CMIP.SOLR_ONLY.historical.r1i1p1f1.Amon.tas.gn.v1",
            project="cmip6",
            source_id="SOLR_ONLY",
            variable_id="tas",
            files=[
                FileAsset(
                    filename="tas_Amon_SOLR_ONLY_historical_r1i1p1f1_gn_200501-201012.nc",
                    href="https://solr.example.org/s.nc",
                    size_bytes=10,
                    start_year=2005,
                    end_year=2010,
                    source="solr",
                )
            ],
        )
        return [rec], []

    monkeypatch.setattr(client, "_fetch_raw_features", _fake_raw)
    monkeypatch.setattr(stac_mod, "search_solr_datasets", _fake_solr_ds)
    res = await client.search(
        Query(project="cmip6", experiment_id=["historical"], variable_id=["tas"],
              years="2000-2014", solr_search=True, limit=5)
    )
    ids = {d.source_id for d in res.datasets}
    assert ids == {"M2", "SOLR_ONLY"}
    assert len(stac_calls) == 2


async def test_three_model_audit_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gzip
    import os
    import time

    from cmipget.discovery import cloud as cloud_mod
    from cmipget.discovery import nodes as nodes_mod
    from cmipget.discovery import parsing as parsing_mod
    from cmipget.discovery import stac as stac_mod
    from cmipget.jobs import journal as journal_mod
    from cmipget.jobs import maintenance as maint_mod
    from cmipget.jobs import worker as worker_mod
    from cmipget.models import (
        DatasetRecord,
        DownloadConfig,
        FileAsset,
        FileDownloadResult,
        JobRecord,
        SearchResult,
    )
    from cmipget.transfer import bandwidth as bw_mod
    from cmipget.transfer import engine as eng_mod
    from cmipget.transfer.ranges import RangeFile

    # 1. (P0) Worker._sync must NOT certify a same-size corrupted file from stale journal VERIFIED
    out1 = tmp_path / "w_out"
    out1.mkdir()
    good = b"0123456789abcdef"
    corrupt = b"XXXXXXXXXXXXXXXX"
    sha_good = hashlib.sha256(good).hexdigest()
    f1 = out1 / "tas.nc"
    f1.write_bytes(corrupt)
    pf1 = PlannedFile(
        dataset_id="ds1", project="cmip6", filename="tas.nc", dest_path=str(f1),
        urls=["https://esgf.example.org/tas.nc"], size_bytes=len(good), sha256=sha_good,
        status="download",
    )
    pl1 = DownloadPlan(
        query=Query(project="cmip6"), output_dir=str(out1), layout="flat",
        total_files=1, files_to_download=1, files_skipped=0, total_bytes=len(good),
        bytes_to_download=len(good), free_disk_bytes=10**9, disk_ok=True,
        exceeds_limit=False, files=[pf1],
    )
    monkeypatch.setenv("CMIPGET_JOBS_DIR", str(tmp_path / "jobs1"))
    jrn = journal_mod.Journal(out1, pl1)
    try:
        jrn.mark(pf1, "VERIFIED")
    finally:
        jrn.close()
    jdir1 = tmp_path / "jobs1" / "job1"
    jdir1.mkdir(parents=True)
    now_iso = "2026-12-28T00:00:00+00:00"
    (jdir1 / "job.json").write_text(
        JobRecord(
            job_id="job1", status="running", created_at=now_iso, updated_at=now_iso,
            output_dir=str(out1), total_files=1, plan_path=str(jdir1 / "plan.json"),
        ).model_dump_json(),
        encoding="utf-8",
    )
    w = worker_mod._Worker(jdir1)
    w._sync(pl1)
    assert pl1.files[0].status == "download"
    assert pl1.files[0]._verified is None
    # Once actually verified in this worker session, _sync preserves skip_verified + fingerprint
    from cmipget.core.filesystem import fingerprint as fs_fp

    f1.write_bytes(good)
    w.done_dests.add(str(f1))
    w.verified_fps[str(f1)] = fs_fp(f1, sha_good)
    w._sync(pl1)
    assert pl1.files[0].status == "skip_verified"
    assert pl1.files[0]._verified == w.verified_fps[str(f1)]

    # 2 & 10. Concurrent success does not clear active 429 cooldown; malformed Retry-After cools 60s
    b = bw_mod._Budget()
    req = httpx.Request("GET", "https://esgf.example.org/a.nc")
    exc_429 = httpx.HTTPStatusError(
        "429", request=req, response=httpx.Response(429, headers={"Retry-After": "5"}, request=req)
    )
    gate = asyncio.Event()

    async def _ok_slot():
        async with b.slot():
            await gate.wait()

    t_ok = asyncio.create_task(_ok_slot())
    await asyncio.sleep(0.01)
    with pytest.raises(httpx.HTTPStatusError):
        async with b.slot():
            raise exc_429
    gate.set()
    await t_ok
    assert b.reason == "HTTP_429" and b.limit == 1 and b.until > time.monotonic()

    b_bad = bw_mod._Budget()
    exc_bad_ra = httpx.HTTPStatusError(
        "429", request=req,
        response=httpx.Response(429, headers={"Retry-After": "invalid"}, request=req),
    )
    with pytest.raises(httpx.HTTPStatusError):
        async with b_bad.slot():
            raise exc_bad_ra
    assert b_bad.until > time.monotonic() + 30

    b_zero = bw_mod._Budget()
    exc_zero = httpx.HTTPStatusError(
        "429", request=req, response=httpx.Response(429, headers={"Retry-After": "0"}, request=req)
    )
    with pytest.raises(httpx.HTTPStatusError):
        async with b_zero.slot():
            raise exc_zero
    assert b_zero.until == 0.0

    # 3. Engine preserves approved HTTP mirror order without upgrading to HTTPS
    out3 = tmp_path / "m_out"
    out3.mkdir()
    tried_urls: list[str] = []

    async def _fake_single(_cl, url, item, dest, *_a, **_kw):
        tried_urls.append(url)
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(good)
        return part, len(good)

    monkeypatch.setattr(eng_mod, "_download_single", _fake_single)
    pf_m = PlannedFile(
        dataset_id="ds1", project="cmip6", filename="m.nc", dest_path=str(out3 / "m.nc"),
        urls=["http://mirror.internal/cmip/m.nc", "https://esgf.example.org/m.nc"],
        size_bytes=len(good), sha256=sha_good, status="download",
    )
    res_m = await eng_mod._download_item(
        None, out3, pf_m, DownloadConfig(segmented=False, fallback_node_lookup=False),  # type: ignore[arg-type]
        None, None, None, None, None, None,
    )
    assert isinstance(res_m, FileDownloadResult) and res_m.status == "downloaded"
    assert tried_urls == ["http://mirror.internal/cmip/m.nc"]

    # 4. Happy Eyeballs interleaves IPv6/IPv4 so hanging IPv6 cannot starve IPv4
    monkeypatch.setattr(
        nodes_mod, "resolve_public_ips",
        lambda _h, _p=443: ["2606:4700::1", "2606:4700::2", "93.184.216.34"],
    )
    attempts: list[str] = []

    class _FakeInner:
        async def connect_tcp(self, host, _port, **_kw):
            attempts.append(host)
            if ":" in host:
                await asyncio.sleep(5.0)
            return f"stream:{host}"

    backend = nodes_mod._SafeNetworkBackend(_FakeInner())
    t0 = time.monotonic()
    stream = await backend.connect_tcp("dualstack.example.org", 443, timeout=0.6)
    assert stream == "stream:93.184.216.34"
    assert time.monotonic() - t0 < 0.5
    assert attempts[:2] == ["2606:4700::1", "93.184.216.34"]

    # 5. Pruning .plans/ protects retained jobs and fresh approval markers
    jroot = tmp_path / "prune_jobs"
    pdir = jroot / ".plans"
    pdir.mkdir(parents=True)
    old_ts = time.time() - 30 * 86400
    pa, pb, pc = "a" * 64, "b" * 64, "c" * 64
    for stem in (pa, pb, pc):
        (pdir / f"{stem}.json").write_text("{}", encoding="utf-8")
        (pdir / f"{stem}.approved").write_text(stem, encoding="utf-8")
        os.utime(pdir / f"{stem}.json", (old_ts, old_ts))
        os.utime(pdir / f"{stem}.approved", (old_ts, old_ts))
    # Plan A has a fresh approval marker
    os.utime(pdir / f"{pa}.approved", None)
    # Plan B is referenced by a retained recent terminal job
    jkeep = jroot / "jkeep"
    jkeep.mkdir()
    (jkeep / "job.json").write_text(
        JobRecord(
            job_id="jkeep", status="completed", created_at=now_iso, updated_at=now_iso,
            output_dir=str(tmp_path / "kout"), total_files=1,
            plan_path=str(jkeep / "plan.json"), authorization={"approved_id": pb},
        ).model_dump_json(),
        encoding="utf-8",
    )
    pr = maint_mod.prune_jobs(jroot, older_than_days=14.0, dry_run=False)
    assert pr["removed_plans"] == 2
    assert (pdir / f"{pa}.json").exists() and (pdir / f"{pa}.approved").exists()
    assert (pdir / f"{pb}.json").exists() and (pdir / f"{pb}.approved").exists()
    assert not (pdir / f"{pc}.json").exists() and not (pdir / f"{pc}.approved").exists()

    # 6. client.plan adds notice when search_res.returned < total_matched (--limit truncation)
    cl = CMIPClient()

    async def _trunc_search(q: Query) -> SearchResult:
        return SearchResult(query=q, total_matched=75, returned=1, datasets=[])

    monkeypatch.setattr(cl, "search", _trunc_search)
    pl_t = await cl.plan(Query(project="cmip6", limit=50), tmp_path / "trunc_out")
    assert any("Matched 75 datasets" in n and "--limit 50" in n for n in pl_t.notices)

    # 7. Lockfile integrity digest covers layout (compact -> flat tamper fails reproduction)
    d_lay = tmp_path / "lay_src"
    d_lay.mkdir()
    (d_lay / "manifest.json").write_text(
        json.dumps({"version": 1, "files": {"tas.nc": {"filename": "tas.nc", "sha256": sha_good}}}),
        encoding="utf-8",
    )
    lf_lay = tmp_path / "layout.lock"
    export_lockfile(d_lay, output_path=lf_lay)
    ldoc = json.loads(lf_lay.read_text(encoding="utf-8"))
    assert ldoc["layout"] == "compact"
    ldoc["layout"] = "flat"
    lf_lay.write_text(json.dumps(ldoc), encoding="utf-8")
    with pytest.raises(ValueError, match="integrity check failed"):
        await reproduce_from_lockfile(
            lf_lay, tmp_path / "lay_out", stac_client=stac_mod.ESGFStacClient()
        )

    # 8. lookup_replica_urls puts confirmed replicas before unconfirmed and runs PID fallback
    sc = stac_mod.ESGFStacClient()
    monkeypatch.setattr(
        sc, "_iter_nodes",
        lambda _p: [
            ("west", "https://west.example.org", "cmip6"),
            ("east", "https://east.example.org", "cmip6"),
        ],
    )

    async def _fake_req(method: str, url: str, *_a, **_kw):
        if method == "GET" and "west.example.org" in url:
            return {
                "id": "CMIP6.CMIP.M.E.r1i1p1f1.Amon.tas.gn.v1",
                "properties": {"retracted": False},
                "assets": {"tas.nc": {"href": "https://unconfirmed.example.org/tas.nc"}},
            }
        if method == "GET" and "east.example.org" in url:
            return {
                "id": "CMIP6.CMIP.M.E.r1i1p1f1.Amon.tas.gn.v1",
                "properties": {"retracted": False},
                "assets": {
                    "tas.nc": {
                        "href": "https://confirmed.example.org/tas.nc",
                        "file:size": 16,
                        "file:checksum": "1220" + sha_good,
                    }
                },
            }
        return {"features": []}

    monkeypatch.setattr(sc, "_request_json", _fake_req)
    both = await sc.lookup_replica_urls(
        "cmip6", "CMIP6.CMIP.M.E.r1i1p1f1.Amon.tas.gn.v1", "tas.nc",
        expected_sha256=sha_good, expected_size=16,
    )
    assert both == [
        "https://confirmed.example.org/tas.nc",
        "https://unconfirmed.example.org/tas.nc",
    ]
    only_c = await sc.lookup_replica_urls(
        "cmip6", "CMIP6.CMIP.M.E.r1i1p1f1.Amon.tas.gn.v1", "tas.nc",
        expected_sha256=sha_good, expected_size=16, require_confirmed=True,
    )
    assert only_c == ["https://confirmed.example.org/tas.nc"]

    # 8b. Unconfirmed direct item still triggers PID fallback for confirmed replica
    sc2 = stac_mod.ESGFStacClient()
    monkeypatch.setattr(sc2, "_iter_nodes", lambda _p: [("west", "https://w.example.org", "cmip6")])

    async def _fake_req_pid(method: str, _url: str, *_a, **_kw):
        if method == "GET":
            return {
                "id": "CMIP6.CMIP.M.E.r1i1p1f1.Amon.tas.gn.v1",
                "properties": {"retracted": False},
                "assets": {"tas.nc": {"href": "https://unconfirmed.example.org/tas.nc"}},
            }
        return {
            "features": [
                {
                    "id": "CMIP6.CMIP.M.E.r1i1p1f1.Amon.tas.gn.v1",
                    "properties": {"retracted": False},
                    "assets": {
                        "tas.nc": {
                            "href": "https://pid-confirmed.example.org/tas.nc",
                            "file:size": 16,
                            "file:checksum": "1220" + sha_good,
                        }
                    },
                }
            ]
        }

    monkeypatch.setattr(sc2, "_request_json", _fake_req_pid)
    pid_urls = await sc2.lookup_replica_urls(
        "cmip6", "CMIP6.CMIP.M.E.r1i1p1f1.Amon.tas.gn.v1", "tas.nc",
        pid="hdl:21.14100/pid1", expected_sha256=sha_good, expected_size=16, require_confirmed=True,
    )
    assert pid_urls == ["https://pid-confirmed.example.org/tas.nc"]

    # 9. Interrupted RangeFile promotion (truncated before replace) is recovered cleanly
    r_dest = tmp_path / "seg.nc"
    r_part = r_dest.with_name("seg.nc.part")
    rf = RangeFile(r_dest, 100, sha_good, 2)
    rf.save(0, 50)
    rf.close()
    with rf.path.open("r+b") as fh:
        fh.write(b"A" * 50)
        fh.truncate(50)
    recovered = RangeFile.finish_interrupted_promotion(r_dest, 100, sha_good, r_part)
    assert recovered == 50
    assert r_part.read_bytes() == b"A" * 50
    assert not rf.path.exists() and not rf.table.exists()

    # 12. catalog cv/sync-cv rejects -p all
    r_cv = CliRunner().invoke(app, ["catalog", "cv", "-p", "all", "--json"])
    assert r_cv.exit_code == 1
    assert json.loads(r_cv.stdout)["status"] == "error"

    # 13. verify --level scientific without --json prints human summary (not raw JSON)
    v_dir = tmp_path / "vsci"
    v_dir.mkdir()
    (v_dir / "manifest.json").write_text(json.dumps({"version": 1, "files": {}}), encoding="utf-8")
    r_vsci = CliRunner().invoke(app, ["verify", str(v_dir), "--level", "scientific"])
    assert "Scientific audit:" in r_vsci.output and not r_vsci.output.lstrip().startswith("{")

    # 14. Cloud version comparison sorts v10 > v9 in both _dedup_rows and _build_index
    rows_v = [
        ("CMIP", "INST", "CESM2", "historical", "r1i1p1f1", "Amon", "tas", "gn", "v9", "gs://b/9"),
        ("CMIP", "INST", "CESM2", "historical", "r1i1p1f1", "Amon", "tas", "gn", "v10", "gs://b/10"),
    ]
    deduped = cloud_mod._dedup_rows(rows_v, Query(project="cmip6", latest=True))
    assert len(deduped) == 1 and deduped[0][8] == "v10"
    csv_gz = tmp_path / "cloud.csv.gz"
    with gzip.open(csv_gz, "wt", encoding="utf-8") as gz:
        gz.write(
            "activity_id,institution_id,source_id,experiment_id,member_id,"
            "table_id,variable_id,grid_label,version,zstore\n"
        )
        for r in rows_v:
            gz.write(",".join(r) + "\n")
    db_p = tmp_path / "cloud.sqlite"
    st_csv = csv_gz.stat()
    cloud_mod._build_index(csv_gz, db_p, "gcs", st_csv.st_size, st_csv.st_mtime_ns)
    idx_rows = cloud_mod._query_cached_db(db_p, st_csv, Query(project="cmip6", latest=True))
    assert idx_rows is not None and len(idx_rows) == 1 and idx_rows[0][8] == "v10"

    # 15. Zero-byte size conflict (0 vs 100) is NOT silently merged
    d_zero = DatasetRecord(
        id="ds0", project="cmip6",
        files=[FileAsset(filename="a.nc", href="https://a.example.org/a.nc", size_bytes=0)],
    )
    d_nonzero = DatasetRecord(
        id="ds0", project="cmip6",
        files=[FileAsset(filename="a.nc", href="https://b.example.org/a.nc", size_bytes=100)],
    )
    merged_z, _, mrep_z = parsing_mod._merge_dataset_records([d_zero], [d_nonzero])
    assert mrep_z == 0 and merged_z[0].files[0].alternate_urls == []


async def test_recheck_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import time

    import httpcore

    from cmipget.core.filesystem import fingerprint as fs_fp
    from cmipget.discovery import nodes as nodes_mod
    from cmipget.jobs import maintenance as maint_mod
    from cmipget.mcp import tools as mcp_tools
    from cmipget.mcp.server import ToolError
    from cmipget.models import DownloadConfig, JobRecord
    from cmipget.output import citation as cite_mod
    from cmipget.transfer import bandwidth as bw_mod
    from cmipget.transfer import engine as eng_mod
    from cmipget.transfer.ranges import RangeFile

    good = b"0123456789abcdef"
    corrupt = b"XXXXXXXXXXXXXXXX"
    sha_good = hashlib.sha256(good).hexdigest()

    # 1. Replacing .part during validation or dest before callback can NEVER cache corrupt bytes:
    #    freshly committed downloads leave result._verified=None so resume verifies actual bytes!
    out1 = tmp_path / "toctou_out"
    out1.mkdir()
    dest1 = out1 / "f.nc"

    async def _fake_dl(_cl, _url, _item, dest, *_a, **_kw):
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(good)
        return part, len(good)

    def _corrupting_validator(path: Path, _var):
        path.write_bytes(corrupt)
        from cmipget.output.postprocess import ValidationResult

        return ValidationResult(status="ok")

    monkeypatch.setattr(eng_mod, "_download_single", _fake_dl)
    pf1 = PlannedFile(
        dataset_id="ds1", project="cmip6", filename="f.nc", dest_path=str(dest1),
        urls=["https://esgf.example.org/f.nc"], size_bytes=len(good), sha256=sha_good,
        status="download",
    )
    res1 = await eng_mod._download_item(
        None, out1, pf1, DownloadConfig(segmented=False, fallback_node_lookup=False),  # type: ignore[arg-type]
        None, None, None, None, None, None, validator=_corrupting_validator,
    )
    assert res1.status == "downloaded" and res1._verified is None
    # On resume, _reuse_local hashes the corrupted file and detects mismatch (does NOT skip!)
    pf1_resumed = pf1.model_copy(update={"status": "skip_verified"})
    pf1_resumed._verified = res1._verified
    reused = await eng_mod._reuse_local(
        pf1_resumed, dest1, out1, DownloadConfig(), None, None, None
    )
    assert reused is not None and reused.status == "failed" and not reused.sha256_verified
    # Once intact file passes _reuse_local, its verified fingerprint IS preserved across resume
    dest1.write_bytes(good)
    ok_reuse = await eng_mod._reuse_local(
        pf1.model_copy(update={"status": "download"}), dest1, out1, DownloadConfig(),
        None, None, None,
    )
    assert ok_reuse is not None and ok_reuse.status == "skipped"
    assert ok_reuse._verified == fs_fp(dest1, sha_good)

    # 2. Happy Eyeballs: DNS timeout & shared deadline raise httpcore.ConnectTimeout;
    #    cancellation during losing-stream cleanup closes the winner cleanly!
    def _slow_dns(_h, _p=443):
        time.sleep(0.15)
        return ["93.184.216.34"]

    monkeypatch.setattr(nodes_mod, "resolve_public_ips", _slow_dns)
    b_dns = nodes_mod._SafeNetworkBackend(object())
    with pytest.raises(httpcore.ConnectTimeout):
        await b_dns.connect_tcp("slowdns.example.org", 443, timeout=0.03)

    monkeypatch.setattr(
        nodes_mod, "resolve_public_ips",
        lambda _h, _p=443: ["2606:4700::1", "93.184.216.34"],
    )
    winner_closed = False
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()

    class _Stream:
        def __init__(self, tag: str):
            self.tag = tag

        async def aclose(self) -> None:
            nonlocal winner_closed
            if self.tag == "v4":
                winner_closed = True

    class _CancelInner:
        async def connect_tcp(self, host, _port, **_kw):
            if ":" in host:
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    cleanup_started.set()
                    await cleanup_release.wait()
                    raise
            return _Stream("v4")

    b_cancel = nodes_mod._SafeNetworkBackend(_CancelInner())
    task = asyncio.create_task(b_cancel.connect_tcp("race.example.org", 443, timeout=1.0))
    await cleanup_started.wait()
    task.cancel()
    cleanup_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert winner_closed is True

    # 2b. Simultaneous winners: cancellation during shielded loser close closes BOTH streams
    closed_both: list[str] = []
    both_started = asyncio.Event()
    close_started = asyncio.Event()
    close_release = asyncio.Event()
    started_hosts: list[str] = []

    class _SimStream:
        def __init__(self, tag: str):
            self.tag = tag

        async def aclose(self) -> None:
            if not close_started.is_set():
                close_started.set()
                await close_release.wait()
            closed_both.append(self.tag)

    class _SimInner:
        async def connect_tcp(self, host, _port, **_kw):
            started_hosts.append(host)
            if len(started_hosts) >= 2:
                both_started.set()
            await both_started.wait()
            return _SimStream(host)

    b_sim = nodes_mod._SafeNetworkBackend(_SimInner())
    t_sim = asyncio.create_task(b_sim.connect_tcp("sim.example.org", 443, timeout=0.4))
    await asyncio.wait_for(close_started.wait(), timeout=2.0)
    t_sim.cancel()
    close_release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t_sim, timeout=2.0)
    assert len(closed_both) == 2

    # 3. rmtree PermissionError and unreadable job.json both protect .plans/
    jroot = tmp_path / "perm_jobs"
    pdir = jroot / ".plans"
    pdir.mkdir(parents=True)
    old_ts = time.time() - 30 * 86400
    aid = "f" * 64
    for ext in (".json", ".approved"):
        p = pdir / f"{aid}{ext}"
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (old_ts, old_ts))
    jold = jroot / "jold"
    jold.mkdir()
    jf = jold / "job.json"
    jf.write_text(
        JobRecord(
            job_id="jold", status="completed", created_at="2020-01-01T00:00:00+00:00",
            updated_at="2020-01-01T00:00:00+00:00", output_dir=str(tmp_path / "o"),
            total_files=1, plan_path=str(jold / "plan.json"), authorization={"approved_id": aid},
        ).model_dump_json(),
        encoding="utf-8",
    )
    os.utime(jf, (old_ts, old_ts))

    def _deny(_p):
        raise PermissionError("denied")

    pr_err = maint_mod.prune_jobs(jroot, older_than_days=14.0, dry_run=False, rmtree=_deny)
    assert pr_err["removed_jobs"] == 0 and pr_err["removed_plans"] == 0
    assert (pdir / f"{aid}.json").exists() and (pdir / f"{aid}.approved").exists()

    # Inaccessible job.json (PermissionError on os.stat) sets unreadable_jobs and skips .plans/
    orig_stat = os.stat

    def _deny_job_stat(p, *a, **kw):
        if Path(p) == jf:
            raise PermissionError("no stat")
        return orig_stat(p, *a, **kw)

    monkeypatch.setattr(maint_mod.os, "stat", _deny_job_stat)
    pr_unr = maint_mod.prune_jobs(jroot, older_than_days=14.0, dry_run=True)
    assert pr_unr["removed_plans"] == 0
    monkeypatch.setattr(maint_mod.os, "stat", orig_stat)

    # 4. Interrupted RangeFile promotion with non-divisible size matches segmented._ranges()
    odd_sz = 101  # _ranges(101, 2) -> (0, 49) len=50, (50, 100) len=51
    r_dest = tmp_path / "odd.nc"
    r_part = r_dest.with_name("odd.nc.part")
    rf = RangeFile(r_dest, odd_sz, sha_good, 2)
    rf.save(0, 50)
    rf.save(1, 10)
    rf.close()
    with rf.path.open("r+b") as fh:
        fh.write(b"B" * 60)
        fh.truncate(60)
    assert RangeFile.finish_interrupted_promotion(r_dest, odd_sz, sha_good, r_part) == 60
    assert r_part.read_bytes() == b"B" * 60

    # 5. Duplicate, empty-duplicate, fictitious-weekday, or trailing Retry-After cools 60s
    req = httpx.Request("GET", "https://esgf.example.org/a.nc")
    for hdrs in (
        [("Retry-After", "Wed, 21 Oct 2015 07:28:00 GMT"), ("Retry-After", "120")],
        [("Retry-After", ""), ("Retry-After", "0")],
        [("Retry-After", "Xxx, 21 Oct 2015 07:28:00 GMT")],
        [("Retry-After", "Wed, 21 Oct 2015 07:28:00 GMT trailing")],
    ):
        b_ra = bw_mod._Budget()
        exc = httpx.HTTPStatusError(
            "429", request=req, response=httpx.Response(429, headers=hdrs, request=req)
        )
        with pytest.raises(httpx.HTTPStatusError):
            async with b_ra.slot():
                raise exc
        assert b_ra.until > time.monotonic() + 30

    # 6. reproduce_from_lockfile keeps per-node metadata separate & warns when no lock SHA exists
    ds_id = "CMIP6.CMIP.M.E.r1i1p1f1.Amon.tas.gn.v1"
    fn = "tas.nc"
    ds_entry = [{
        "dataset_id": ds_id, "project": "cmip6", "source_id": "M", "experiment_id": "E",
        "variable_id": "tas", "member": "r1i1p1f1", "grid": "gn", "version": "v1",
        "pid": None, "handle_url": None,
        "files": [{"filename": fn, "rel_path": fn, "size_bytes": 16, "sha256": sha_good}],
    }]
    lk_mix = tmp_path / "mix.lock"
    lk_mix.write_text(json.dumps({
        "schema_version": 1, "layout": "flat",
        "lock_sha256": cite_mod._lock_digest(1, "flat", ds_entry), "datasets": ds_entry,
    }), encoding="utf-8")

    class _TwoNodeStac:
        proxy = None

        def _iter_nodes(self, _p):
            return [("west", "https://w.example.org", "cmip6"),
                    ("east", "https://e.example.org", "cmip6")]

        def _get_client(self):
            return None

        async def _request_json(self, _m, url):
            if "w.example.org" in url:
                return {
                    "id": ds_id, "properties": {"retracted": False},
                    "assets": {fn: {
                        "href": "https://confirmed.example.org/tas.nc",
                        "file:size": 16, "file:checksum": "1220" + sha_good,
                    }},
                }
            return {
                "id": ds_id, "properties": {"retracted": False},
                "assets": {fn: {"href": "https://unconfirmed.example.org/tas.nc"}},
            }

        async def lookup_replica_urls(self, *_a, **_kw):
            return []

    rep_mix = await reproduce_from_lockfile(
        lk_mix, tmp_path / "mix_out", stac_client=_TwoNodeStac()  # type: ignore[arg-type]
    )
    assert rep_mix.files[0].urls == ["https://confirmed.example.org/tas.nc"]

    # Lockfile with neither SHA nor size emits explicit last-resort notice without promising SHA
    ds_nometa = json.loads(json.dumps(ds_entry))
    ds_nometa[0]["files"][0]["sha256"] = None
    ds_nometa[0]["files"][0]["size_bytes"] = None
    lk_no = tmp_path / "nometa.lock"
    lk_no.write_text(json.dumps({
        "schema_version": 1, "layout": "flat",
        "lock_sha256": cite_mod._lock_digest(1, "flat", ds_nometa), "datasets": ds_nometa,
    }), encoding="utf-8")
    rep_no = await reproduce_from_lockfile(
        lk_no, tmp_path / "no_out", stac_client=_TwoNodeStac()  # type: ignore[arg-type]
    )
    assert any("no locked SHA-256 available" in n for n in rep_no.notices)

    # 6b. Unconfirmed node 1 local_path must NOT leak onto confirmed node 2 when lock lacks rel_path
    ds_nolp = json.loads(json.dumps(ds_entry))
    ds_nolp[0]["files"][0]["rel_path"] = None
    lk_lp = tmp_path / "lp.lock"
    lk_lp.write_text(json.dumps({
        "schema_version": 1, "layout": "drs",
        "lock_sha256": cite_mod._lock_digest(1, "drs", ds_nolp), "datasets": ds_nolp,
    }), encoding="utf-8")

    class _UnconfFirstStac:
        proxy = None

        def _iter_nodes(self, _p):
            return [("west", "https://w.example.org", "cmip6"),
                    ("east", "https://e.example.org", "cmip6")]

        def _get_client(self):
            return None

        async def _request_json(self, _m, url):
            if "w.example.org" in url:
                return {
                    "id": ds_id, "properties": {"retracted": False},
                    "assets": {fn: {
                        "href": "https://unconfirmed.example.org/thredds/fileServer/wrong/tas.nc",
                        "file:local_path": "wrong/tas.nc",
                    }},
                }
            return {
                "id": ds_id, "properties": {"retracted": False},
                "assets": {fn: {
                    "href": "https://confirmed.example.org/thredds/fileServer/right/tas.nc",
                    "file:local_path": "right/tas.nc",
                    "file:size": 16, "file:checksum": "1220" + sha_good,
                }},
            }

        async def lookup_replica_urls(self, *_a, **_kw):
            return []

    rep_lp = await reproduce_from_lockfile(
        lk_lp, tmp_path / "lp_out", stac_client=_UnconfFirstStac()  # type: ignore[arg-type]
    )
    assert rep_lp.files[0].dest_path.endswith("right/tas.nc")

    # 7. CLI sync-cv -p all, MCP manage_catalog cv/sync_cv, and verify scientific --json
    r_scv = CliRunner().invoke(app, ["catalog", "sync-cv", "-p", "all", "--json"])
    assert r_scv.exit_code == 1 and json.loads(r_scv.stdout)["status"] == "error"
    for act in ("cv", "sync_cv"):
        with pytest.raises(ToolError, match="cmip7"):
            await mcp_tools.manage_catalog(action=act, project="all")

    vdir = tmp_path / "vsci_json"
    vdir.mkdir()
    (vdir / "manifest.json").write_text(json.dumps({"version": 1, "files": {}}), encoding="utf-8")
    r_vj = CliRunner().invoke(app, ["verify", str(vdir), "--level", "scientific", "--json"])
    parsed_vj = json.loads(r_vj.stdout)
    assert "verification" in parsed_vj and "science" in parsed_vj

    # 8. Dashboard navigation.js busy notice guard present and preview synced
    nav_src = (
        Path(__file__).resolve().parents[2] / "src/cmipget/web/static/js/navigation.js"
    ).read_text(encoding="utf-8")
    assert "Another request is still running" in nav_src

    # 9. Python 3.10 Optional[Annotated[..., Option/Argument]] unwrapping in CLI wrapper
    from typing import Annotated, Optional

    import typer

    from cmipget.cli.common import _unwrap_opt_annotated

    ann = Annotated[Path | None, typer.Option("--dir")]
    assert _unwrap_opt_annotated(Optional[ann]) == ann  # noqa: UP045
    assert _unwrap_opt_annotated(Path | None) == (Path | None)
