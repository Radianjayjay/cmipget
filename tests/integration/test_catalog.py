from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from cmipget.discovery.stac import ESGFStacClient
from cmipget.models import (
    CloudStoreRecord,
    DatasetRecord,
    FileAsset,
    Query,
    SearchResult,
)
from cmipget.planning.planner import build_plan
from cmipget.validation.manifest import write_cloud_manifest_entry
from cmipget.validation.verify import verify_manifest
from tests.fixtures.payloads import _sha256


def test_build_plan_dedup_reevaluates_corrupt_skip_and_verify_relative_paths(
    tmp_path: Path,
) -> None:
    good = b"good-bytes"
    corrupt = b"bad!-bytes"  # Same byte length as good!
    assert len(good) == len(corrupt)
    dest = tmp_path / "cmip7" / "historical" / "tas" / "M" / "f.nc"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(corrupt)

    q = Query(project="cmip7", variable_id=["tas"])
    # Asset 1 has no sha256 -> initially looks like skip_verified by size match;
    # Asset 2 backfills sha256 -> build_plan MUST re-verify and flip back to "download"!
    ds1 = DatasetRecord(
        id="p1",
        project="cmip7",
        source_id="M",
        experiment_id="historical",
        variable_id="tas",
        files=[
            FileAsset(filename="f.nc", href="https://p.org/f.nc", size_bytes=len(good), sha256=None)
        ],
    )
    ds2 = ds1.model_copy(
        update={
            "id": "s1",
            "files": [
                FileAsset(
                    filename="f.nc",
                    href="https://s.org/f.nc",
                    size_bytes=len(good),
                    sha256=_sha256(good),
                    source="stac",
                )
            ],
        }
    )
    plan = build_plan(
        q,
        SearchResult(query=q, total_matched=2, returned=2, datasets=[ds1, ds2]),
        tmp_path,
    )
    assert len(plan.files) == 1
    assert plan.files[0].status == "download" and plan.files_to_download == 1

    # Relative path resolution & symlink containment in verify_manifest
    store = CloudStoreRecord(
        provider="aws",
        source_id="CanESM5",
        experiment_id="historical",
        member_id="r1i1p1f1",
        table_id="Omon",
        variable_id="tos",
        grid_label="gn",
        zstore="s3://cmip6-pds/a/",
        https_url="https://cmip6-pds.s3.amazonaws.com/a/",
    )
    nc = tmp_path / "tos.nc"
    nc.write_bytes(b"ok")
    mpath = write_cloud_manifest_entry(
        tmp_path,
        store=store,
        dest=nc,
        size_bytes=2,
        sha256=_sha256(b"ok"),
        source="cloud_zarr_aws",
        note="cloud mirror",
    )
    # Relative manifest entry resolves against manifest root, not CWD
    rel_data = json.loads(mpath.read_text(encoding="utf-8"))
    assert "tos.nc" in rel_data["files"]
    ver = verify_manifest(mpath)
    assert ver.ok == 1 and os.path.basename(ver.results[0].dest_path) == "tos.nc"


@pytest.mark.asyncio
async def test_cmip6_solr_joint_discovery_merge_and_stac_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha_stac, sha_awi = _sha256(b"stac"), _sha256(b"awi")
    sha_bad = _sha256(b"conflict")
    awi_fn = "tos_Oday_AWI-CM-1-1-MR_historical_r1i1p1f1_gn_18500101-18501231.nc"
    can_fn = "tos_Oday_CanESM5_historical_r1i1p1f1_gn_18500101-18501231.nc"
    stac_id = "CMIP6.CMIP.CCCma.CanESM5.historical.r1i1p1f1.Oday.tos.gn.v20190429"
    awi_id = "CMIP6.CMIP.AWI.AWI-CM-1-1-MR.historical.r1i1p1f1.Oday.tos.gn.v20181218"
    stac_down = False

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "/search" in u and "esgf.io" in u:
            if stac_down:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "numberMatched": 1,
                    "features": [
                        {
                            "id": stac_id,
                            "properties": {
                                "cmip6:source_id": "CanESM5",
                                "cmip6:experiment_id": "historical",
                                "cmip6:variable_id": "tos",
                                "cmip6:table_id": "Oday",
                                "cmip6:variant_label": "r1i1p1f1",
                                "cmip6:grid_label": "gn",
                                "version": "v20190429",
                            },
                            "assets": {
                                can_fn: {
                                    "href": f"https://stac.example.org/{can_fn}",
                                    "file:size": 100,
                                    "file:checksum": f"1220{sha_stac}",
                                }
                            },
                        }
                    ],
                },
            )
        if u.startswith("https://solr.mock.org/esg-search/search"):
            return httpx.Response(
                200,
                json={
                    "response": {
                        "numFound": 3,
                        "docs": [
                            {
                                "title": [awi_fn],
                                "dataset_id": [f"{awi_id}|esgf3.dkrz.de"],
                                "source_id": ["AWI-CM-1-1-MR"],
                                "experiment_id": ["historical"],
                                "variable_id": ["tos"],
                                "table_id": ["Oday"],
                                "variant_label": ["r1i1p1f1"],
                                "grid_label": ["gn"],
                                "version": ["1"],
                                "size": [200],
                                "checksum": [sha_awi],
                                "checksum_type": ["SHA256"],
                                "url": [
                                    f"https://esgf3.dkrz.de/thredds/fileServer/CMIP6/CMIP6/{awi_fn}|nc|HTTPServer",
                                    f"http://esgf3.dkrz.de/thredds/fileServer/cmip6/{awi_fn}|nc|HTTPServer",
                                ],
                            },
                            {
                                "title": [can_fn],
                                "dataset_id": [f"{stac_id}|rep"],
                                "source_id": ["CanESM5"],
                                "experiment_id": ["historical"],
                                "variable_id": ["tos"],
                                "table_id": ["Oday"],
                                "variant_label": ["r1i1p1f1"],
                                "grid_label": ["gn"],
                                "version": ["20190429"],
                                "checksum": [sha_stac],
                                "checksum_type": ["SHA256"],
                                "url": [f"https://solr-rep.example.org/{can_fn}|nc|HTTPServer"],
                            },
                            {
                                "title": [can_fn],
                                "dataset_id": [f"{stac_id}|bad"],
                                "source_id": ["CanESM5"],
                                "checksum": [sha_bad],
                                "checksum_type": ["SHA256"],
                                "url": [f"https://conflict.example.org/{can_fn}|nc|HTTPServer"],
                            },
                        ],
                    }
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        "cmipget.discovery.solr.DEFAULT_SOLR_ENDPOINTS",
        ("https://solr.mock.org/esg-search/search",),
    )
    q = Query(project="cmip6", variable_id=["tos"], table_id=["Oday"], solr_search=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        res = await ESGFStacClient(node="west", http_client=hc).search(q)
        assert res.returned == 2 and res.discovery_nodes == ["west", "solr"]
        by_m = {d.source_id: d for d in res.datasets}
        can_alts = by_m["CanESM5"].files[0].alternate_urls
        assert f"https://solr-rep.example.org/{can_fn}" in can_alts
        assert f"https://conflict.example.org/{can_fn}" not in can_alts
        assert by_m["AWI-CM-1-1-MR"].version == "v20181218"
        awi_f = by_m["AWI-CM-1-1-MR"].files[0]
        assert awi_f.source == "solr" and awi_f.sha256 == sha_awi
        assert awi_f.href == f"https://esgf3.dkrz.de/thredds/fileServer/cmip6/{awi_fn}"

        stac_down = True
        res_fallback = await ESGFStacClient(http_client=hc).search(q)
        assert res_fallback.returned == 2 and res_fallback.discovery_nodes == ["solr"]


def test_sanitize_download_urls_and_adopt_directory(tmp_path: Path) -> None:
    from cmipget.core.security import sanitize_download_urls
    from cmipget.validation.verify import adopt_directory

    https_u = "https://esgf.example.org/thredds/fileServer/cmip6/CMIP6/a.nc"
    http_u = "http://esgf.example.org/thredds/fileServer/cmip6/CMIP6/a.nc"
    cleaned, reasons = sanitize_download_urls(
        [
            "https://esgf.example.org/thredds/fileServer/CMIP6/CMIP6/a.nc",
            "https://esgf.example.org/thredds/fileServer/cmip7/CMIP7/a.nc",
            "https://esgf.example.org/thredds/fileServer/cmip6/CMIP6/CMIP/a.nc",
            "https://esgf.example.org/thredds/fileServer/cmip6/dir/",
            http_u,
            "http://127.0.0.1:8080/a.nc",
            "http://10.0.0.5/a.nc",
            "ftp://bad.org/a.nc",
        ],
        filename="a.nc",
        allow_private=True,
    )
    assert {"duplicate_project_path", "directory_url", "unsafe_url"} <= set(reasons)
    assert "https://esgf.example.org/thredds/fileServer/cmip6/CMIP6/CMIP/a.nc" in cleaned
    assert cleaned.index(https_u) < cleaned.index(http_u)
    assert "http://127.0.0.1:8080/a.nc" in cleaned and "http://10.0.0.5/a.nc" in cleaned

    out = tmp_path / "adopt"
    f_have = "tos_Oday_AWI-CM-1-1-MR_historical_r1i1p1f1_gn_18500101-18501231.nc"
    f_miss = "tos_Oday_MPI-ESM1-2-HR_historical_r1i1p1f1_gn_18500101-18501231.nc"
    have_p = out / "cmip6" / "historical" / "tos" / "AWI-CM-1-1-MR" / f_have
    have_p.parent.mkdir(parents=True)
    have_p.write_bytes(b"nc-bytes")
    (out / "extra.nc").write_bytes(b"extra")
    (out / "partial.nc.part").write_bytes(b"tmp")
    (out / "link.nc").symlink_to(have_p)

    urls_txt = tmp_path / "urls.txt"
    urls_txt.write_text(
        "\n".join(
            [
                f"http://esgf.example.org/cmip6/{f_have}",
                f"https://esgf.example.org/CMIP6/CMIP6/{f_miss}",
                f"https://esgf.example.org/cmip6/{f_miss}",
                f"  out={f_miss}",
                f"  checksum=sha-256={'a' * 64}",
                "https://esgf.example.org/dir/",
            ]
        ),
        encoding="utf-8",
    )
    plan = adopt_directory(out, urls_file=urls_txt, compute_checksums=True)
    assert plan.files_skipped == 2 and plan.files_to_download == 1
    by_name = {f.filename: f for f in plan.files}
    assert by_name[f_have].status == "skip_verified"
    assert by_name[f_have].sha256 == _sha256(b"nc-bytes")
    assert by_name[f_miss].urls == [f"https://esgf.example.org/cmip6/{f_miss}"]
    assert "partial.nc.part" not in by_name and "link.nc" not in by_name
    assert verify_manifest(out).ok == 2


async def test_cmip6_empty_stac_and_solr_audit(tmp_path, monkeypatch):
    series = "CMIP6.CMIP.CSIRO-ARCCSS.ACCESS-CM2.historical.r1i1p1f1.Amon.tas.gn"
    dataset = series + ".v20191108"
    sha = "a" * 64
    calls = []
    stac_status = 404
    props = {"retracted": True}
    doc = {
        "title": "tas.nc",
        "dataset_id": dataset + "|nci",
        "source_id": "ACCESS-CM2",
        "variable_id": "tas",
        "checksum": sha,
        "url": ["https://example.org/tas.nc|nc|HTTPServer"],
    }

    def handler(req):
        if req.url.host == "solr.example.org":
            calls.append(req.url.params)
            return httpx.Response(200, json={"response": {"docs": [doc]}})
        if req.url.path.endswith("/search"):
            return httpx.Response(200, json={"features": [], "numberMatched": 0})
        return httpx.Response(stac_status, json={"properties": props})

    monkeypatch.setattr(
        "cmipget.discovery.solr.DEFAULT_SOLR_ENDPOINTS", ("https://solr.example.org/",)
    )
    meta = dict(project="cmip6", source="solr", dataset_id=dataset, filename="tas.nc", sha256=sha)
    files = {
        "tas.nc": meta,
        "copy/tas.nc": {**meta, "sha256": "b" * 64},
        "other.nc": {**meta, "filename": "other.nc"},
    }
    (tmp_path / "manifest.json").write_text(json.dumps({"files": files}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = ESGFStacClient(node="west", http_client=hc)
        result = await client.search(
            Query(project="cmip6", source_id=["ACCESS-CM2"], variable_id=["tas"])
        )
        assert result.discovery_nodes == ["west", "solr"] and result.datasets[0].id == dataset
        audit = await client.audit_manifest(tmp_path)
        assert len(calls) == 2 and calls[-1]["grid_label"] == "gn"
        assert calls[-1]["latest"] == "true" and calls[-1]["retracted"] == "false"
        assert [r.status for r in audit.results] == ["current", "error", "error"]
        assert audit.results[0].latest_version == "v20191108"
        doc["retracted"] = True
        assert (await client.audit_manifest(tmp_path)).current == 0
        del doc["retracted"]
        doc["dataset_id"] = series + ".v20240101"
        assert (await client.audit_manifest(tmp_path)).superseded == 3
        doc["dataset_id"] = series + ".v20100101"
        assert (await client.audit_manifest(tmp_path)).errors == 3
        doc["dataset_id"] = dataset.replace(".gn.", ".gr.")
        assert (await client.audit_manifest(tmp_path)).results[0].status == "not_found"
        stac_status = 200
        assert (await client.audit_manifest(tmp_path)).retracted == 3
        assert len(calls) == 6
        props.clear()
        doc["dataset_id"] = dataset
        assert (await client.audit_manifest(tmp_path)).current == 1
        assert len(calls) == 7


@pytest.mark.asyncio
async def test_solr_incomplete_pagination_warns_instead_of_reporting_empty_success():
    from cmipget.discovery.solr import search_solr_datasets

    def serve(request):
        if request.url.params["offset"] == "0":
            return httpx.Response(200, json={"response": {"docs": [{}] * 500, "numFound": 501}})
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        records, warnings = await search_solr_datasets(
            Query(project="cmip6"),
            endpoints=("https://node.example.org/search",),
            http_client=client,
        )
    assert not records and warnings and "503" in warnings[0]
