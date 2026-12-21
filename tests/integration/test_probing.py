from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from cmipget.discovery.probe import probe_thredds_catalog, probe_time_gaps
from cmipget.discovery.semantics import filter_complete_series
from cmipget.discovery.stac import ESGFStacClient
from cmipget.models import (
    DatasetRecord,
    FileAsset,
    Query,
)
from cmipget.output.exporter import export_plan
from cmipget.planning.planner import build_plan


@pytest.mark.asyncio
async def test_prober_security_utf16_xml_redirect_daily_and_caps() -> None:
    prefix = "tas_day_ModelD_historical_r1i1p1f1_gn_"
    xml_ok = f"""<?xml version="1.0" encoding="UTF-8"?>
<catalog xmlns="http://www.unidata.ucar.edu/namespaces/thredds/InvCatalog/v1.0" version="1.2">
  <service name="all" serviceType="HTTPServer" base="/thredds/fileServer/" />
  <dataset name="{prefix}18500101-18501231.nc" urlPath="dir/{prefix}18500101-18501231.nc"/>
  <dataset name="{prefix}18510101-18511231.nc" urlPath="dir/{prefix}18510101-18511231.nc"/>
  <dataset name="{prefix}bad_traversal.nc" urlPath="../../../etc/passwd"/>
  <dataset name="{prefix}18520101-18521231.nc" urlPath="dir/{prefix}18520101-18521231.nc"/>
</catalog>"""

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if u.endswith("/catalog.xml"):
            return httpx.Response(200, text=xml_ok)
        if "18510101-18511231.nc" in u:
            # Cross-origin redirect must be blocked!
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/secret"})
        if "18520101-18521231.nc" in u:
            # 0-byte content-length rejected
            return httpx.Response(200, headers={"Content-Length": "0"})
        return httpx.Response(404)

    ds = DatasetRecord(
        id="ds-daily",
        project="cmip6",
        files=[
            FileAsset(
                filename=f"{prefix}18500101-18501231.nc",
                href=f"https://thredds.example.org/thredds/fileServer/dir/{prefix}18500101-18501231.nc",
                size_bytes=500,
            )
        ],
    )
    notices = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"x" * (2**21 + 1)))
    ) as large:
        assert await probe_thredds_catalog(ds, large, notices=notices) == []
        assert "thredds.example.org" in notices[0] and "Unindexed" in notices[0]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        # max_head_probes=1 must stop after 1 probe and never append unverified 1852!
        assert await probe_thredds_catalog(ds, client, max_head_probes=1) == []
        assert await probe_thredds_catalog(ds, client, max_head_probes=10) == []

    # UTF-16 encoded XML entity attack must be blocked by Expat
    utf16_payload = (
        '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE a [<!ENTITY x "hi">]><catalog/>'
    ).encode("utf-16")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=utf16_payload))
    ) as client_u16:
        assert await probe_thredds_catalog(ds, client_u16) == []

    # probe_time_gaps handles text/plain soft-404 and overlapping spans properly
    p_gap = "tas_mon_glb_g100_ModelO_historical_r1i1p1f1_"
    ds_overlap = DatasetRecord(
        id="ds-ov",
        project="cmip7",
        files=[
            FileAsset(
                filename=f"{p_gap}185001-186912.nc",
                href=f"https://plain.org/d/{p_gap}185001-186912.nc",
            ),
            FileAsset(
                filename=f"{p_gap}185501-186412.nc",
                href=f"https://plain.org/d/{p_gap}185501-186412.nc",
            ),
            FileAsset(
                filename=f"{p_gap}188001-188912.nc",
                href=f"https://plain.org/d/{p_gap}188001-188912.nc",
            ),
        ],
    )
    probed_urls: list[str] = []

    def ov_handler(request: httpx.Request) -> httpx.Response:
        probed_urls.append(str(request.url))
        return httpx.Response(200, text="Not found", headers={"Content-Type": "text/plain"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(ov_handler)) as c_ov:
        assert await probe_time_gaps(ds_overlap, c_ov, max_guesses=5) == []
    # Only the true gap 187001-187912 (not false 1865-1879) should be probed
    assert any("187001-187912" in u for u in probed_urls)
    assert not any("186501" in u for u in probed_urls)


@pytest.mark.asyncio
async def test_probe_missing_one_member_and_borrowed_complete_cell_measures_audit(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if request.url.path == "/collections/cmip7/items/ds-old":
            return httpx.Response(
                200,
                json={
                    "id": "ds-old",
                    "properties": {
                        "latest": False,
                        "retracted": False,
                        "cmip7:source_id": "M1",
                        "cmip7:experiment_id": "historical",
                        "cmip7:variable_id": "tos",
                    },
                    "assets": {},
                },
            )
        if request.url.path == "/collections/cmip7/items/ds-ret":
            return httpx.Response(
                200, json={"id": "ds-ret", "properties": {"retracted": True}, "assets": {}}
            )
        if request.url.path == "/collections/cmip7/items/ds-ok":
            return httpx.Response(
                200,
                json={
                    "id": "ds-ok",
                    "properties": {"latest": True, "retracted": False, "version": "20261001"},
                    "assets": {},
                },
            )
        if request.url.path == "/search":
            body = json.loads(request.content.decode("utf-8"))
            filt = json.dumps(body.get("filter") or {})
            if "areacello" in filt:
                return httpx.Response(
                    200,
                    json={
                        "numberMatched": 1,
                        "features": [
                            {
                                "id": "fx-areacello",
                                "properties": {
                                    "cmip7:source_id": "M1",
                                    "cmip7:variable_id": "areacello",
                                    "cmip7:frequency": "fx",
                                    "cmip7:realm": ["ocean"],
                                },
                                "assets": {
                                    "areacello_fx.nc": {
                                        "href": "https://discovery.west.esgf.io/files/areacello_fx.nc",
                                        "file:size": 500,
                                    }
                                },
                            }
                        ],
                    },
                )
            if "latest" in filt and "M1" in filt and "tos" in filt and "ds-old" not in u:
                return httpx.Response(
                    200,
                    json={
                        "numberMatched": 1,
                        "features": [
                            {
                                "id": "ds-new-v2",
                                "properties": {"version": "20261101", "latest": True},
                                "assets": {},
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "numberMatched": 3,
                    "features": [
                        {
                            "id": "m1-tos",
                            "properties": {
                                "cmip7:source_id": "M1",
                                "cmip7:experiment_id": "historical",
                                "cmip7:variable_id": "tos",
                                "cmip7:variant_label": "r1i1p1f1",
                                "cmip7:realm": ["ocean"],
                            },
                            "assets": {
                                "tos_m1.nc": {
                                    "href": "https://discovery.west.esgf.io/thredds/fileServer/d/tos_m1.nc",
                                    "file:size": 100,
                                },
                                "ref": {
                                    "href": "https://discovery.west.esgf.io/k.parq",
                                    "protocol": "kerchunk",
                                },
                            },
                        },
                        {
                            "id": "m1-tas",
                            "properties": {
                                "cmip7:source_id": "M1",
                                "cmip7:experiment_id": "historical",
                                "cmip7:variable_id": "tas",
                                "cmip7:variant_label": "r1i1p1f1",
                                "cmip7:realm": ["atmos"],
                            },
                            "assets": {},
                        },
                        {
                            # Incomplete M2 (has tas only, no tos) -> dropped by --complete!
                            "id": "m2-tas",
                            "properties": {
                                "cmip7:source_id": "M2",
                                "cmip7:experiment_id": "historical",
                                "cmip7:variable_id": "tas",
                                "cmip7:variant_label": "r1i1p1f1",
                            },
                            "assets": {},
                        },
                    ],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        stac = ESGFStacClient(node="west", http_client=client)
        q = Query(
            project="cmip7",
            experiment_id=["historical"],
            variable_id=["tos", "tas"],
            require_complete=True,
            with_cell_measures=True,
        )
        res = await stac.search(q)

    # M2 dropped; M1 kept + areacello attached; kerchunk_url captured
    assert {d.source_id for d in res.datasets} == {"M1"}
    assert any(d.variable_id == "areacello" for d in res.datasets)
    assert any("--complete" in n for n in res.notices)
    assert any("areacello" in n for n in res.notices)

    plan = build_plan(q, res, tmp_path)
    assert export_plan(plan, "opendap").strip() == (
        "https://discovery.west.esgf.io/thredds/dodsC/d/tos_m1.nc"
    )
    assert export_plan(plan, "kerchunk").strip() == "https://discovery.west.esgf.io/k.parq"

    # Also test standalone filter_complete_series is idempotent when ancillary datasets exist
    kept_c, c_notes = filter_complete_series(q, res.datasets)
    assert len(kept_c) >= 2 and c_notes == []

    # Verify partitioned --complete query fetches each experiment bucket independently
    seen_buckets: list[str] = []

    def part_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        ftext = json.dumps(body.get("filter") or {})
        seen_buckets.append(ftext)
        exp = "historical" if "historical" in ftext else "esm-hist"
        return httpx.Response(
            200,
            json={
                "numberMatched": 1,
                "features": [
                    {
                        "id": f"m1-{exp}-tos",
                        "properties": {
                            "cmip7:source_id": "M1",
                            "cmip7:experiment_id": exp,
                            "cmip7:variable_id": "tos",
                            "cmip7:variant_label": "r1i1p1f1",
                        },
                        "assets": {},
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(part_handler)) as pclient:
        p_res = await ESGFStacClient(node="west", http_client=pclient).search(
            Query(
                project="cmip7",
                experiment_id=["historical", "esm-hist"],
                variable_id=["tos"],
                require_complete=True,
                one_member=True,
            )
        )
    assert len(seen_buckets) == 2 and {d.experiment_id for d in p_res.datasets} == {
        "historical",
        "esm-hist",
    }

    # Audit manifest test across current, retracted, superseded, unindexed, cloud_mirror
    mpath = tmp_path / "manifest.json"
    mpath.write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    str(tmp_path / "ok.nc"): {
                        "filename": "ok.nc",
                        "project": "cmip7",
                        "dataset_id": "ds-ok",
                        "source": "stac",
                    },
                    str(tmp_path / "ret.nc"): {
                        "filename": "ret.nc",
                        "project": "cmip7",
                        "dataset_id": "ds-ret",
                        "source": "stac",
                    },
                    str(tmp_path / "old.nc"): {
                        "filename": "old.nc",
                        "project": "cmip7",
                        "dataset_id": "ds-old",
                        "source": "stac",
                    },
                    str(tmp_path / "g.nc"): {
                        "filename": "g.nc",
                        "project": "cmip7",
                        "dataset_id": "ds-g",
                        "source": "guessed",
                    },
                    str(tmp_path / "c.nc"): {
                        "filename": "c.nc",
                        "project": "cmip6",
                        "dataset_id": "gs://cmip6/x/",
                        "source": "cloud_zarr_gcs",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        audit_rep = await ESGFStacClient(node="west", http_client=client).audit_manifest(tmp_path)
    by_name = {r.filename: r for r in audit_rep.results}
    assert by_name["ok.nc"].status == "current"
    assert by_name["ret.nc"].status == "retracted"
    assert by_name["old.nc"].status == "superseded"
    assert by_name["old.nc"].latest_dataset_id == "ds-new-v2"
    assert by_name["g.nc"].status == "unindexed"
    assert by_name["c.nc"].status == "cloud_mirror"


@pytest.mark.asyncio
async def test_complete_one_member_group_limit_cell_measures_and_audit_edge_cases(
    tmp_path: Path,
) -> None:
    from cmipget.discovery.parsing import parse_stac_feature

    # Asset key with traversal path is rejected
    bad_rec = parse_stac_feature(
        {
            "id": "bad-key",
            "properties": {},
            "assets": {"../../evil.nc": {"href": "https://example.org/a.nc"}},
        },
        "cmip7",
        "west",
    )
    assert bad_rec.files == []

    # 302 cross-origin redirect on STAC search is rejected
    def xorig_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(xorig_handler)) as xclient:
        with pytest.raises(RuntimeError, match="redirect"):
            await ESGFStacClient(node="west", http_client=xclient).search(Query(project="cmip7"))

    # --complete + --one-member keeps one consistent variant per model and --limit preserves groups;
    # --with-cell-measures fetches both atmos and ocean fields without false ambiguity warnings.
    def stac_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/collections/cmip7/items/ds-ok":
            return httpx.Response(
                200,
                json={
                    "id": "ds-ok",
                    "properties": {"latest": True, "retracted": False},
                    "assets": {},
                },
            )
        if p != "/search":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        ftext = json.dumps(body.get("filter") or {})
        if "areacella" in ftext:
            return httpx.Response(
                200,
                json={
                    "numberMatched": 1,
                    "features": [
                        {
                            "id": "fx-areacella",
                            "properties": {
                                "cmip7:source_id": "M1",
                                "cmip7:variable_id": "areacella",
                                "cmip7:frequency": "fx",
                                "cmip7:realm": ["atmos"],
                                "cmip7:variant_label": "r99i1p1f1",
                                "cmip7:grid_label": "gn",
                            },
                            "assets": {
                                "areacella_fx.nc": {
                                    "href": "https://discovery.west.esgf.io/a.nc",
                                    "file:size": 10,
                                }
                            },
                        }
                    ],
                },
            )
        if "areacello" in ftext:
            return httpx.Response(
                200,
                json={
                    "numberMatched": 1,
                    "features": [
                        {
                            "id": "fx-areacello",
                            "properties": {
                                "cmip7:source_id": "M1",
                                "cmip7:variable_id": "areacello",
                                "cmip7:frequency": "fx",
                                "cmip7:realm": ["ocean"],
                                "cmip7:variant_label": "r88i1p1f1",
                                "cmip7:grid_label": "gn",
                            },
                            "assets": {
                                "areacello_fx.nc": {
                                    "href": "https://discovery.west.esgf.io/o.nc",
                                    "file:size": 10,
                                }
                            },
                        }
                    ],
                },
            )
        if "sftlf" in ftext or "sftof" in ftext:
            return httpx.Response(200, json={"numberMatched": 0, "features": []})

        def mk_feat(src: str, exp: str, var: str, rlzn: str, suffix: str) -> dict:
            return {
                "id": f"{src}-{exp}-{var}-{rlzn}-{suffix}",
                "properties": {
                    "cmip7:source_id": src,
                    "cmip7:experiment_id": exp,
                    "cmip7:variable_id": var,
                    "cmip7:variant_label": rlzn,
                    "cmip7:grid_label": "gn",
                    "cmip7:variable_branding_suffix": suffix,
                    "cmip7:realm": ["ocean" if var == "tos" else "atmos"],
                },
                "assets": {},
            }

        exp = "historical" if "historical" in ftext else "esm-hist"
        var = "tas" if '"tas"' in ftext else "tos"
        feats = [
            mk_feat("M1", exp, var, "r1i1p1f1", "s1"),
            mk_feat("M1", exp, var, "r2i1p1f1", "s1"),
            mk_feat("M2", exp, var, "r1i1p1f1", "s1"),
        ]
        if exp == "esm-hist":
            feats.append(mk_feat("M1", exp, var, "r2i1p1f1", "extra"))
        return httpx.Response(200, json={"numberMatched": len(feats), "features": feats})

    async with httpx.AsyncClient(transport=httpx.MockTransport(stac_handler)) as hc:
        stac = ESGFStacClient(node="west", http_client=hc)
        res = await stac.search(
            Query(
                project="cmip7",
                experiment_id=["historical", "esm-hist"],
                variable_id=["tas", "tos"],
                require_complete=True,
                one_member=True,
                with_cell_measures=True,
                limit=5,  # M1 group (4) + M2 group (4) > 5 -> must align at 4!
            )
        )
    prim = [d for d in res.datasets if d.variable_id in ("tas", "tos")]
    anc = [d for d in res.datasets if d.variable_id in ("areacella", "areacello")]
    assert len(prim) == 4 and {d.source_id for d in prim} == {"M1"}
    assert {d.variant_label for d in prim} == {"r1i1p1f1"}
    assert {d.variable_id for d in anc} == {"areacella", "areacello"}
    assert all(w.field != "variant_label" for w in res.warnings)

    # audit_manifest: missing project/dataset_id, "..", and cloud_mirror count conservation
    mpath = tmp_path / "audit_manifest.json"
    mpath.write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    "ok.nc": {"filename": "ok.nc", "project": "cmip7", "dataset_id": "ds-ok"},
                    "missing.nc": {"filename": "missing.nc", "project": None, "dataset_id": None},
                    "dotdot.nc": {"filename": "dotdot.nc", "project": "cmip7", "dataset_id": ".."},
                    "cloud.nc": {
                        "filename": "cloud.nc",
                        "project": "cmip6",
                        "dataset_id": "gs://cmip6/x/",
                        "source": "cloud_zarr_gcs",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(stac_handler)) as hc2:
        rep = await ESGFStacClient(node="west", http_client=hc2).audit_manifest(mpath)
    assert rep.total == 4
    assert rep.current == 1 and rep.cloud_mirror == 1 and rep.errors == 2
    assert (
        rep.current + rep.retracted + rep.superseded + rep.unindexed + rep.cloud_mirror + rep.errors
        == rep.total
    )
