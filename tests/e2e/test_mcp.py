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

from cmipget.mcp.tools import download_datasets, plan_download, resolve_terms, verify_local_files
from cmipget.models import (
    DownloadPlan,
    PlannedFile,
    Query,
    SearchResult,
)


async def _async_val(val: object) -> object:
    return val


@pytest.mark.asyncio
async def test_mcp_direct_tools_guards_and_isolated_stdio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "cmipget.discovery.stac.ESGFStacClient.get_summaries",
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

    from cmipget.mcp.server import _normalize_str_list
    from cmipget.mcp.tools import export_download_list, search_datasets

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

    from cmipget.mcp.tools import manage_catalog

    monkeypatch.setenv("CMIPGET_CACHE_DIR", str(tmp_path / "cat_cache"))
    ref_out = await manage_catalog(action="refresh", project="cmip7", variable_id=["tas"])
    assert ref_out["project"] == "cmip7" and "diff" in ref_out
    off_out = await manage_catalog(action="offline", project="cmip7", variable_id=["tas"])
    assert off_out["offline"] is True and len(off_out["coverage"]) >= 1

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
                "manage_catalog",
                "prune_jobs",
                "adopt_local_files",
                "generate_citations",
                "reproduce_lockfile",
            } == names
            schemas = {t.name: t.model_dump(by_alias=True)["inputSchema"] for t in tools_res.tools}
            assert schemas["plan_download"]["properties"]["freeze_plan"]["default"] is False
            assert schemas["repair_download"]["properties"]["dry_run"]["default"] is True
            assert schemas["prune_jobs"]["properties"]["dry_run"]["default"] is True
            assert "plan_sha256" in schemas["control_download_job"]["required"]
            assert "action" in schemas["manage_catalog"]["required"]

            sub_add = await session.call_tool(
                "manage_catalog",
                {
                    "action": "subscribe",
                    "name": "cmip7-tas",
                    "project": "cmip7",
                    "variable_id": ["tas"],
                },
            )
            assert sub_add.is_error is False
            assert json.loads(sub_add.content[0].text)["auto_download"] is False

            sub_list = await session.call_tool("manage_catalog", {"action": "subscriptions"})
            assert sub_list.is_error is False
            assert len(json.loads(sub_list.content[0].text)["subscriptions"]) == 1

            offline_res = await session.call_tool(
                "manage_catalog", {"action": "offline", "project": "cmip7", "variable_id": ["tas"]}
            )
            assert offline_res.is_error is False
            assert json.loads(offline_res.content[0].text)["total_matched"] == 0

            prune_res = await session.call_tool("prune_jobs", {"dry_run": True})
            assert prune_res.is_error is False
            assert json.loads(prune_res.content[0].text)["removed_jobs"] == 0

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
