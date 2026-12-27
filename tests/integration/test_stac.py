from __future__ import annotations

import json

import httpx
import pytest

from cmipget import CMIPClient
from cmipget.discovery.parsing import build_cql2_filter, parse_multihash_sha256, parse_stac_feature
from cmipget.discovery.stac import ESGFStacClient
from cmipget.models import Query


def test_client_facets_accepts_positional_fields_and_query(monkeypatch) -> None:
    query = Query(project="cmip6")
    fields = ["source_id"]

    async def facets(self, project, *, fields, query):
        return project, fields, query

    monkeypatch.setattr(ESGFStacClient, "facets", facets)
    assert CMIPClient().facets_sync("cmip6", fields, query) == ("cmip6", fields, query)


def test_multihash_cql2_and_url_sanitization() -> None:
    digest = "a" * 64
    assert parse_multihash_sha256(f"1220{digest}") == digest
    assert parse_multihash_sha256(digest.upper()) == digest
    assert parse_multihash_sha256("bad") is None

    q7 = Query(project="cmip7", variable_id=["tas", "pr"], branding_suffix=["tavg-h2m-hxy-u"])
    flt7 = build_cql2_filter(q7, "cmip7")
    assert flt7 is not None and flt7["op"] == "and"
    props = [a["args"][0]["property"] for a in flt7["args"]]
    assert "cmip7:variable_id" in props
    assert "cmip7:variable_branding_suffix" in props

    q6 = Query(project="cmip6", table_id=["Amon"], variable_id=["tas"])
    flt6 = build_cql2_filter(q6, "cmip6")
    assert flt6 is not None
    props6 = [a["args"][0]["property"] for a in flt6["args"]]
    assert "cmip6:table_id" in props6

    rec = parse_stac_feature(
        {
            "id": "bad-assets",
            "properties": {"cmip7:variable_id": "tas"},
            "assets": {
                "bad_url.nc": {"href": "https://evil.example/a\nb.nc", "file:size": 10},
                "bad\nkey.nc": {"href": "https://ok.example/a.nc", "file:size": 10},
                "good.nc": {"href": "https://ok.example/good.nc", "file:size": True},
            },
        },
        "cmip7",
        "west",
    )
    assert len(rec.files) == 1
    assert rec.files[0].filename == "good.nc"
    assert rec.files[0].size_bytes is None


@pytest.mark.asyncio
async def test_stac_failover_merge_pagination_facets_and_lazy_client() -> None:
    lazy = ESGFStacClient()
    assert lazy._client is None
    await lazy.aclose()

    digest1 = "1" * 64
    digest2 = "2" * 64
    page2_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "discovery.west.esgf.io" in url:
            if url.endswith("/aggregate"):
                return httpx.Response(504, json={"error": "timeout"})
            return httpx.Response(502, json={"error": "bad gateway"})

        if url == "https://discovery.east.esgf.io/collections/CMIP7":
            return httpx.Response(
                200,
                json={
                    "id": "CMIP7",
                    "summaries": {
                        "cmip7:source_id": ["ACCESS-ESM1-6"],
                        "cmip7:experiment_id": ["historical"],
                        "cmip7:variable_id": ["tas"],
                    },
                },
            )

        if url == "https://discovery.east.esgf.io/search":
            body = json.loads(request.content.decode())
            assert body["collections"] == ["CMIP7"]
            if body.get("token") == "page2":
                page2_bodies.append(body)
                return httpx.Response(
                    200,
                    json={
                        "numberMatched": 2,
                        "features": [
                            {
                                "id": "ds-2",
                                "properties": {
                                    "cmip7:source_id": "ACCESS-ESM1-6",
                                    "cmip7:experiment_id": "historical",
                                    "cmip7:variable_id": "tas",
                                    "cmip7:frequency": "mon",
                                    "cmip7:variant_label": "r2i1p1f1",
                                    "size": 200,
                                },
                                "assets": {
                                    "tas_mon_200001-201412.nc": {
                                        "href": "https://example.org/f2.nc",
                                        "file:size": 200,
                                        "file:checksum": f"1220{digest2}",
                                    }
                                },
                            }
                        ],
                        "links": [],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "numberMatched": 2,
                    "features": [
                        {
                            "id": "ds-1",
                            "properties": {
                                "cmip7:source_id": "ACCESS-ESM1-6",
                                "cmip7:experiment_id": "historical",
                                "cmip7:variable_id": "tas",
                                "cmip7:frequency": "mon",
                                "cmip7:variant_label": "r1i1p1f1",
                                "size": 100,
                            },
                            "assets": {
                                "globus": {
                                    "href": "https://app.globus.org/file-manager?origin_id=abc",
                                    "protocol": "globus",
                                    "type": "text/html",
                                },
                                "reference_file": {
                                    "href": "https://example.org/ref.parq",
                                    "protocol": "kerchunk",
                                    "type": "application/kerchunk",
                                },
                                "tas_mon_185001-199912.nc": {
                                    "href": "https://example.org/f1.nc",
                                    "file:size": 100,
                                    "file:checksum": f"1220{digest1}",
                                    "alternate": {
                                        "mirror": {"href": "https://mirror.example.org/f1.nc"}
                                    },
                                },
                            },
                        }
                    ],
                    "links": [
                        {
                            "rel": "next",
                            "method": "POST",
                            "href": "/search",
                            "merge": True,
                            "body": {"token": "page2"},
                        }
                    ],
                },
            )

        if url == "https://discovery.east.esgf.io/aggregate":
            return httpx.Response(504, json={"error": "timeout"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        stac = ESGFStacClient(http_client=hc)
        res = await stac.search(
            Query(project="cmip7", variable_id=["tas"], years="2005-2010", limit=10)
        )
        assert res.total_matched == 2
        assert res.returned == 1  # years="2005-2010" dropped 1850-1999 dataset!
        assert res.datasets[0].id == "ds-2"
        assert res.discovery_nodes == ["east"]
        assert page2_bodies and page2_bodies[0]["collections"] == ["CMIP7"]
        assert "filter" in page2_bodies[0]

        # Table passed to CMIP7 must fail closed in both search and facets
        bad_q = await stac.search(Query(project="cmip7", table_id=["Amon"]))
        assert bad_q.total_matched == 0
        assert any(h.field == "table_id" for h in bad_q.hints)

        bad_fac = await stac.facets("cmip7", query=Query(project="cmip7", table_id=["Amon"]))
        assert bad_fac.facets == {} and bad_fac.warnings

        # Unfiltered facets falls back to summaries on 504
        fac_sum = await stac.facets("cmip7", fields=["source_id,variable_id"])
        assert fac_sum.source == "summaries"
        assert fac_sum.node == "east"
        assert "source_id" in fac_sum.facets and "variable_id" in fac_sum.facets

        # Filtered facets falls back to search_sample on 504
        fac_sample = await stac.facets(
            "cmip7", fields=["source_id"], query=Query(project="cmip7", variable_id=["tas"])
        )
        assert fac_sample.source == "search_sample"
        assert fac_sample.facets["source_id"][0].count == 2


@pytest.mark.asyncio
async def test_stac_rejects_cross_origin_next_link() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "numberMatched": 2,
                "features": [{"id": "ds-1", "properties": {}, "assets": {}}],
                "links": [{"rel": "next", "method": "GET", "href": "https://evil.example/next"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        stac = ESGFStacClient(node="west", http_client=hc)
        with pytest.raises(RuntimeError, match="cross-origin"):
            await stac.search(Query(project="cmip7", limit=5))
