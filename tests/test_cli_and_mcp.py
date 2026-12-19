from __future__ import annotations

import gzip
import io
import json
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from typer.testing import CliRunner

from cmipget.cli import app
from cmipget.cloud import CloudUnavailableError
from cmipget.mcp_server import download_datasets, plan_download, resolve_terms, verify_local_files
from cmipget.models import (
    AuditFileResult,
    AuditReport,
    CloudSearchResult,
    CloudStoreRecord,
    DownloadPlan,
    DownloadReport,
    PlannedFile,
    Query,
    SearchResult,
)

runner = CliRunner()


async def _async_val(val: object) -> object:
    return val


def test_cli_skill_mcp_config_and_json_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res_ver = runner.invoke(app, ["--version"])
    assert res_ver.exit_code == 0 and "0.1.2" in res_ver.stdout

    res_skill = runner.invoke(app, ["skill", "show"])
    assert res_skill.exit_code == 0 and "cmipget-agent" in res_skill.stdout
    res_skill_json = runner.invoke(app, ["skill", "show", "--json"])
    assert res_skill_json.exit_code == 0
    assert json.loads(res_skill_json.stdout)["skill"] == "cmipget-agent"

    res_install = runner.invoke(
        app, ["skill", "install", "--target", "custom", "--dir", str(tmp_path), "--json"]
    )
    assert res_install.exit_code == 0
    assert (tmp_path / "cmipget-agent" / "SKILL.md").is_file()

    for args in (["mcp", "config", "--command", "uvx"], ["mcp", "config", "--json"]):
        res_cfg = runner.invoke(app, args)
        assert res_cfg.exit_code == 0
        cfg = json.loads(res_cfg.stdout)
        assert cfg["mcpServers"]["cmipget"] == {"command": "uvx", "args": ["cmipget", "mcp"]}

    monkeypatch.setattr(
        "cmipget.stac.ESGFStacClient.get_summaries",
        lambda *_a, **_kw: _async_val({"variable_id": ["tas"], "experiment_id": ["scen7-h"]}),
    )
    res_check = runner.invoke(app, ["check", "地表气温", "高排放", "--json"])
    assert res_check.exit_code == 0
    payload = json.loads(res_check.stdout)
    assert payload["project"] == "cmip7"
    assert payload["resolved"][0]["matches"] == ["tas"]
    assert "scen7-h" in payload["resolved"][1]["matches"]

    bad_yr = runner.invoke(app, ["search", "-yr", "bad", "--json"])
    assert bad_yr.exit_code == 2 and json.loads(bad_yr.stdout)["status"] == "error"

    # Unescaped Rich tags in CLI errors/help must not crash or strip [cloud]
    markup_yr = runner.invoke(app, ["search", "-yr", "[/red]boom"])
    assert markup_yr.exit_code == 2
    help_cloud = runner.invoke(app, ["cloud", "download", "--help"])
    assert help_cloud.exit_code == 0 and "cmipget[cloud]" in help_cloud.stdout

    bad_cfg = runner.invoke(app, ["download", "--concurrency", "0", "--json"])
    assert bad_cfg.exit_code == 2 and json.loads(bad_cfg.stdout)["status"] == "error"

    bad_max_gb = runner.invoke(app, ["plan", "--max-gb", "-1", "--json"])
    assert bad_max_gb.exit_code == 2

    bad_max_stores = runner.invoke(app, ["cloud", "download", "--max-stores", "-1", "--json"])
    assert bad_max_stores.exit_code == 2

    monkeypatch.setenv("CMIPGET_JOBS_DIR", str(tmp_path / "jobs"))
    bad_job = runner.invoke(app, ["jobs", "status", "missing123", "--json"])
    assert bad_job.exit_code == 1 and json.loads(bad_job.stdout)["status"] == "error"

    bad_verify = runner.invoke(app, ["verify", str(tmp_path / "nope"), "--json"])
    assert bad_verify.exit_code == 1 and json.loads(bad_verify.stdout)["status"] == "error"


def test_cli_download_safety_guard_notices_and_flag_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = Query(project="cmip7", variable_id=["tas"])
    fake_plan = DownloadPlan(
        query=q,
        output_dir=str(tmp_path),
        layout="compact",
        total_files=1,
        files_to_download=1,
        files_skipped=0,
        total_bytes=20 * 1024**3,
        bytes_to_download=20 * 1024**3,
        free_disk_bytes=100 * 1024**3,
        disk_ok=True,
        exceeds_limit=True,
        max_total_gb=10.0,
        notices=["Probed 1 file(s) via catalog.xml"],
    )
    monkeypatch.setattr("cmipget.client.CMIPClient.plan_sync", lambda *_a, **_kw: fake_plan)
    res = runner.invoke(app, ["download", "-o", str(tmp_path), "--json"])
    assert res.exit_code == 2
    assert json.loads(res.stdout)["status"] == "confirmation_required"

    # Verify new flags propagate into Query, CMIPClient, and DownloadConfig + notices emitted
    captured: dict[str, object] = {}

    def fake_search_sync(self, query: Query) -> SearchResult:
        captured["search_q"] = query
        return SearchResult(query=query, total_matched=0, returned=0, datasets=[])

    def fake_plan_sync(self, query: Query, *args, **kwargs) -> DownloadPlan:
        captured["plan_q"] = query
        captured["mirrors"] = self.mirrors
        captured["local_roots"] = self.local_roots
        return DownloadPlan(
            query=query,
            output_dir=str(tmp_path),
            layout="compact",
            total_files=0,
            files_to_download=0,
            files_skipped=0,
            total_bytes=0,
            bytes_to_download=0,
            free_disk_bytes=10**11,
            disk_ok=True,
            exceeds_limit=False,
            notices=["Incomplete series dropped"],
        )

    def fake_dl_sync(self, plan: DownloadPlan, cfg, *args, **kwargs) -> DownloadReport:
        captured["cfg"] = cfg
        return DownloadReport(
            output_dir=str(tmp_path),
            layout="compact",
            started_at="2026-01-01T00:00:00Z",
            finished_at="2026-01-01T00:00:01Z",
            total_files=0,
            downloaded=0,
            skipped=0,
            failed=0,
            total_bytes_downloaded=0,
            manifest_path=str(tmp_path / "manifest.json"),
            results=[],
        )

    monkeypatch.setattr("cmipget.client.CMIPClient.search_sync", fake_search_sync)
    monkeypatch.setattr("cmipget.client.CMIPClient.plan_sync", fake_plan_sync)
    monkeypatch.setattr("cmipget.client.CMIPClient.download_sync", fake_dl_sync)

    res_s = runner.invoke(
        app,
        ["search", "-v", "tos", "--probe-missing", "--complete", "--with-cell-measures", "--json"],
    )
    assert res_s.exit_code == 0
    assert captured["search_q"].probe_missing is True
    assert captured["search_q"].require_complete is True
    assert captured["search_q"].with_cell_measures is True

    # Invalid `--mirror` fails on search? search no longer has --mirror (was a dead no-op)
    res_bad_flag = runner.invoke(app, ["search", "--mirror", "https://m.org"])
    assert res_bad_flag.exit_code != 0

    pool = tmp_path / "pool"
    pool.mkdir()
    res_d = runner.invoke(
        app,
        [
            "download",
            "-o",
            str(tmp_path),
            "--probe-missing",
            "--complete",
            "--with-cell-measures",
            "--no-solr-fallback",
            "--mirror",
            "https://mirror.example.org",
            "--local-root",
            str(pool),
            "--json",
        ],
    )
    assert res_d.exit_code == 0
    out_d = json.loads(res_d.stdout)
    assert out_d["notices"] == ["Incomplete series dropped"]
    assert captured["cfg"].solr_fallback is False
    assert captured["mirrors"] == ["https://mirror.example.org"]
    assert captured["local_roots"] == [str(pool)]

    # Verify audit CLI command output
    monkeypatch.setattr(
        "cmipget.client.CMIPClient.audit_sync",
        lambda *_a, **_kw: AuditReport(
            manifest_path=str(tmp_path / "manifest.json"),
            total=1,
            current=1,
            retracted=0,
            superseded=0,
            unindexed=0,
            errors=0,
            results=[
                AuditFileResult(
                    filename="a.nc",
                    dest_path=str(tmp_path / "a.nc"),
                    dataset_id="ds1",
                    source="stac",
                    status="current",
                )
            ],
        ),
    )
    res_audit = runner.invoke(app, ["audit", str(tmp_path), "--json"])
    assert res_audit.exit_code == 0 and json.loads(res_audit.stdout)["current"] == 1

    # Verify export --format opendap
    export_plan = DownloadPlan(
        query=q,
        output_dir=str(tmp_path),
        layout="compact",
        total_files=1,
        files_to_download=1,
        files_skipped=0,
        total_bytes=100,
        bytes_to_download=100,
        free_disk_bytes=10**11,
        disk_ok=True,
        exceeds_limit=False,
        files=[
            PlannedFile(
                dataset_id="ds1",
                project="cmip7",
                filename="a.nc",
                dest_path=str(tmp_path / "a.nc"),
                urls=["https://node.example.org/thredds/fileServer/cmip7/a.nc"],
                size_bytes=100,
            )
        ],
    )
    monkeypatch.setattr("cmipget.client.CMIPClient.plan_sync", lambda *_a, **_kw: export_plan)
    res_exp = runner.invoke(app, ["export", "--format", "opendap", "-o", str(tmp_path), "--json"])
    assert res_exp.exit_code == 0
    assert "/thredds/dodsC/cmip7/a.nc" in json.loads(res_exp.stdout)["content"]

    assert (
        runner.invoke(
            app, ["search", "-p", "cmip6", "-v", "tos", "--solr-search", "--json"]
        ).exit_code
        == 0
    )
    assert captured["search_q"].solr_search is True

    monkeypatch.setattr("cmipget.client.CMIPClient.plan_sync", fake_plan_sync)
    res_dl = runner.invoke(
        app,
        [
            "download",
            "-o",
            str(tmp_path),
            "-p",
            "cmip6",
            "--solr-search",
            "--check-netcdf",
            "--validate-cmd",
            "python -c pass",
            "--json",
        ],
    )
    assert res_dl.exit_code == 0 and captured["plan_q"].solr_search is True
    assert captured["cfg"].validate_netcdf is True
    assert captured["cfg"].validate_cmd == "python -c pass"

    adopt_dir = tmp_path / "cli_adopt"
    adopt_dir.mkdir()
    (adopt_dir / "tos_Oday_M1_historical_r1i1p1f1_gn_2000.nc").write_bytes(b"abc")
    res_adopt = runner.invoke(app, ["adopt", str(adopt_dir), "--checksums", "--json"])
    assert res_adopt.exit_code == 0 and json.loads(res_adopt.stdout)["files_skipped"] == 1
    res_ver = runner.invoke(
        app,
        [
            "verify",
            str(adopt_dir),
            "--check-netcdf",
            "--validate-cmd",
            f'"{sys.executable}" -c "import sys; sys.exit(0)"',
            "--json",
        ],
    )
    assert res_ver.exit_code == 0 and json.loads(res_ver.stdout)["ok"] == 1


def test_cli_cloud_search_and_download_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = Query(project="cmip6", variable_id=["tos"], table_id=["Omon"])
    store1 = CloudStoreRecord(
        provider="gcs",
        source_id="CanESM5",
        experiment_id="historical",
        member_id="r1i1p1f1",
        table_id="Omon",
        variable_id="tos",
        grid_label="gn",
        version="20190429",
        zstore="gs://cmip6/CMIP6/CMIP/CCCma/CanESM5/historical/r1i1p1f1/Omon/tos/gn/v20190429/",
        https_url="https://storage.googleapis.com/cmip6/CMIP6/CMIP/CCCma/CanESM5/historical/r1i1p1f1/Omon/tos/gn/v20190429/",
    )
    store2 = store1.model_copy(
        update={
            "source_id": "GFDL-CM4",
            "zstore": "gs://cmip6/CMIP6/CMIP/NOAA-GFDL/GFDL-CM4/historical/r1i1p1f1/Omon/tos/gn/v20180701/",
        }
    )

    # Empty stores emits no_matches instead of completed
    empty_res = CloudSearchResult(
        query=q, providers=["gcs"], total_matched=0, returned=0, stores=[]
    )
    monkeypatch.setattr("cmipget.client.CMIPClient.search_cloud_sync", lambda *_a, **_kw: empty_res)
    res_empty = runner.invoke(app, ["cloud", "download", "-v", "tos", "-t", "Omon", "--json"])
    assert res_empty.exit_code == 0 and json.loads(res_empty.stdout)["status"] == "no_matches"

    # Non-empty search + guard
    two_res = CloudSearchResult(
        query=q,
        providers=["gcs"],
        total_matched=2,
        returned=2,
        stores=[store1, store2],
        notices=["Cloud Zarr mirror notice"],
    )
    monkeypatch.setattr("cmipget.client.CMIPClient.search_cloud_sync", lambda *_a, **_kw: two_res)
    res_s = runner.invoke(app, ["cloud", "search", "-v", "tos", "-t", "Omon", "--json"])
    assert res_s.exit_code == 0 and json.loads(res_s.stdout)["returned"] == 2

    res_guard = runner.invoke(
        app, ["cloud", "download", "-v", "tos", "-t", "Omon", "--max-stores", "1", "--json"]
    )
    assert (
        res_guard.exit_code == 2
        and json.loads(res_guard.stdout)["status"] == "confirmation_required"
    )

    # Partial failure preserves exported list and handles non-OSError exceptions (e.g. TypeError)
    def partial_export(self, store, **_kw):
        if store.source_id == "CanESM5":
            return {"filename": "canesm.nc", "dest_path": str(tmp_path / "canesm.nc")}
        raise TypeError("Unsupported type for store_like")

    monkeypatch.setattr("cmipget.client.CMIPClient.download_cloud_store_sync", partial_export)
    res_partial = runner.invoke(
        app,
        ["cloud", "download", "-v", "tos", "-t", "Omon", "-o", str(tmp_path), "--yes", "--json"],
    )
    assert res_partial.exit_code == 1
    p_json = json.loads(res_partial.stdout)
    assert p_json["status"] == "completed_with_errors"
    assert len(p_json["exported"]) == 1 and len(p_json["failed"]) == 1

    # Missing extras fails fast cleanly under JSON
    def raise_missing(*_a, **_kw):
        raise CloudUnavailableError("Cloud NetCDF export requires cmipget[cloud]")

    monkeypatch.setattr("cmipget.client.CMIPClient.download_cloud_store_sync", raise_missing)
    res_err = runner.invoke(
        app,
        ["cloud", "download", "-v", "tos", "-t", "Omon", "-o", str(tmp_path), "--yes", "--json"],
    )
    assert res_err.exit_code == 1 and "cmipget[cloud]" in json.loads(res_err.stdout)["error"]


@pytest.mark.asyncio
async def test_mcp_direct_tools_guards_and_isolated_stdio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "cmipget.stac.ESGFStacClient.get_summaries",
        lambda *_a, **_kw: _async_val({"variable_id": ["pr", "tasmax"]}),
    )
    out = await resolve_terms(["降水", "最高气温"], project="cmip7")
    assert out["resolved"][0]["matches"] == ["pr"]
    assert out["resolved"][1]["matches"] == ["tasmax"]

    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps({"version": 1, "files": {}}), encoding="utf-8")
    ver = await verify_local_files(str(tmp_path), validate_netcdf=True)
    assert ver["total"] == 0 and ver["failed"] == 0
    import inspect

    assert "validate_cmd" not in inspect.signature(verify_local_files).parameters
    assert "validate_cmd" not in inspect.signature(download_datasets).parameters

    from cmipget.mcp_server import _normalize_str_list, export_download_list, search_datasets

    seen_q: list[Query] = []
    monkeypatch.setattr(
        "cmipget.client.CMIPClient.search",
        lambda _s, q: (
            seen_q.append(q)
            or _async_val(SearchResult(query=q, total_matched=0, returned=0, datasets=[]))
        ),
    )
    await search_datasets(project="cmip6", variable_id=["tos"], solr_search=True)
    assert seen_q[-1].solr_search is True

    assert _normalize_str_list([]) is None
    assert _normalize_str_list(f"/a{os.pathsep}/b", split_pathsep=True) == ["/a", "/b"]

    # Verify disk_ok guard takes precedence over exceeds_limit in _plan_and_guard
    q = Query(project="cmip7", variable_id=["tas"])
    monkeypatch.setattr(
        "cmipget.client.CMIPClient.search",
        lambda *_a, **_kw: _async_val(
            SearchResult(query=q, total_matched=0, returned=0, datasets=[])
        ),
    )
    monkeypatch.setattr(
        "cmipget.client.CMIPClient.plan",
        lambda *_a, **_kw: _async_val(
            DownloadPlan(
                query=q,
                output_dir=str(tmp_path),
                layout="compact",
                total_files=1,
                files_to_download=1,
                files_skipped=0,
                total_bytes=50 * 1024**3,
                bytes_to_download=50 * 1024**3,
                free_disk_bytes=10 * 1024**3,
                disk_ok=False,
                exceeds_limit=True,
                max_total_gb=10.0,
            )
        ),
    )
    dl_guard = await download_datasets(output_dir=str(tmp_path), variable_id=["tas"])
    assert dl_guard["status"] == "insufficient_disk_space"

    p_out = await plan_download(
        output_dir=str(tmp_path), variable_id=["tas"], mirrors="https://m.org"
    )
    assert p_out["total_files"] == 1

    monkeypatch.setattr(
        "cmipget.client.CMIPClient.plan",
        lambda *_a, **_kw: _async_val(
            DownloadPlan(
                query=q,
                output_dir=str(tmp_path),
                layout="compact",
                total_files=1,
                files_to_download=1,
                files_skipped=0,
                total_bytes=100,
                bytes_to_download=100,
                free_disk_bytes=10**11,
                disk_ok=True,
                exceeds_limit=False,
                files=[
                    PlannedFile(
                        dataset_id="ds1",
                        project="cmip7",
                        filename="a.nc",
                        dest_path=str(tmp_path / "a.nc"),
                        urls=["https://node.example.org/a.nc"],
                    )
                ],
            )
        ),
    )
    exp_out = await export_download_list(output_dir=str(tmp_path), fmt="opendap")
    assert exp_out["file_count"] == 0

    # Isolated stdio subprocess env so host ~/.config or CMIPGET_* never leaks into tests
    iso_dir = tmp_path / "mcp_iso"
    cloud_cache = iso_dir / "cache" / "cloud"
    cloud_cache.mkdir(parents=True)
    csv_text = (
        "activity_id,institution_id,source_id,experiment_id,member_id,table_id,variable_id,"
        "grid_label,zstore,dcpp_init_year,version\n"
        "CMIP,CCCma,CanESM5,historical,r1i1p1f1,Omon,tos,gn,"
        "gs://cmip6/CMIP6/CMIP/CCCma/CanESM5/historical/r1i1p1f1/Omon/tos/gn/v20190429/,,20190429\n"
    )
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(csv_text.encode("utf-8"))
    (cloud_cache / "pangeo-cmip6-gcs.csv.gz").write_bytes(buf.getvalue())

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("CMIPGET_") and k != "XDG_CONFIG_HOME"
    }
    clean_env["CMIPGET_JOBS_DIR"] = str(iso_dir / "jobs")
    clean_env["CMIPGET_CACHE_DIR"] = str(iso_dir / "cache")
    clean_env["XDG_CONFIG_HOME"] = str(iso_dir / "cfg")

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "cmipget.mcp_server"],
        env=clean_env,
    )
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.instructions
            prompt = await session.get_prompt(
                "download_cmip_data", {"request": "只检查本地文件", "output_dir": str(iso_dir)}
            )
            message = prompt.messages[0].content.text
            assert init.instructions in message and "只检查本地文件" in message
            assert str(iso_dir) in message
            tools_res = await session.list_tools()
            names = {t.name for t in tools_res.tools}
            assert {
                "list_facets",
                "resolve_terms",
                "search_datasets",
                "plan_download",
                "download_datasets",
                "start_download_job",
                "get_download_status",
                "cancel_download_job",
                "verify_local_files",
                "audit_local_files",
                "export_download_list",
                "search_cloud_mirrors",
                "check_environment",
                "run_approved_plan",
                "control_download_job",
                "diagnose_download",
                "repair_download",
                "audit_scientific_data",
                "acquisition_report",
            } == names
            schemas = {t.name: t.model_dump(by_alias=True)["inputSchema"] for t in tools_res.tools}
            assert schemas["plan_download"]["properties"]["freeze_plan"]["default"] is False
            assert schemas["repair_download"]["properties"]["dry_run"]["default"] is True
            assert "plan_sha256" in schemas["control_download_job"]["required"]

            cloud_call = await session.call_tool(
                "search_cloud_mirrors",
                {"provider": "gcs", "variable_id": ["tos"], "table_id": ["Omon"]},
            )
            assert cloud_call.is_error is False
            cloud_payload = json.loads(cloud_call.content[0].text)
            assert cloud_payload["total_matched"] == 1

            err_verify = await session.call_tool(
                "verify_local_files", {"path": str(tmp_path / "missing_dir")}
            )
            assert err_verify.is_error is True
            assert "Manifest not found" in err_verify.content[0].text

            err_job = await session.call_tool("get_download_status", {"job_id": "../../etc"})
            assert err_job.is_error is True and "Invalid job_id" in err_job.content[0].text
