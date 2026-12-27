from __future__ import annotations

import asyncio
import json
from collections import Counter
from typing import Any

import httpx
import pytest

from cmipget.discovery.stac import ESGFStacClient
from cmipget.models import Query


def _filter_value(node: Any, property_name: str) -> Any:
    if not isinstance(node, dict):
        return None
    args = node.get("args") or []
    if args and args[0] == {"property": property_name}:
        return args[1]
    for arg in args:
        if (value := _filter_value(arg, property_name)) is not None:
            return value
    return None


def _requested_variables(body: dict[str, Any]) -> list[str]:
    value = _filter_value(body.get("filter"), "cmip7:variable_id")
    return value if isinstance(value, list) else [value]


def _feature(
    dataset_id: str,
    variable: str,
    *,
    experiment: str = "historical",
    realm: str = "atmos",
    with_file: bool = False,
) -> dict[str, Any]:
    return {
        "id": dataset_id,
        "properties": {
            "cmip7:source_id": "M1",
            "cmip7:experiment_id": experiment,
            "cmip7:variable_id": variable,
            "cmip7:variant_label": "r1i1p1f1",
            "cmip7:grid_label": "gn",
            "cmip7:realm": [realm],
            "cmip7:frequency": "fx" if with_file else "mon",
        },
        "assets": {
            f"{variable}.nc": {
                "href": f"https://files.example.org/{variable}.nc",
                "file:size": 10,
            }
        }
        if with_file
        else {},
    }


async def test_empty_search_skips_summary_request_when_no_hint_can_use_it() -> None:
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path != "/search":
            raise AssertionError("A variant-only empty search cannot produce vocabulary hints")
        return httpx.Response(200, json={"numberMatched": 0, "features": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await ESGFStacClient(http_client=http).search(
            Query(project="cmip7", variant_label=["r1i1p1f1"])
        )

    assert result.datasets == []
    assert result.hints == []
    assert paths == ["/search", "/search"]


async def test_empty_search_preserves_vocabulary_hints() -> None:
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/search":
            return httpx.Response(200, json={"numberMatched": 0, "features": []})
        if request.url.path == "/collections/cmip7":
            return httpx.Response(200, json={"summaries": {"cmip7:variable_id": ["tas", "pr"]}})
        raise AssertionError(request.url)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await ESGFStacClient(node="west", http_client=http).search(
            Query(project="cmip7", variable_id=["taz"])
        )

    assert paths == ["/search", "/collections/cmip7"]
    assert len(result.hints) == 1
    assert result.hints[0].field == "variable_id"
    assert result.hints[0].suggested_values == ["tas"]


async def test_cell_measures_share_searches_and_keep_result_order() -> None:
    searches = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/search"
        body = json.loads(request.content)
        variables = _requested_variables(body)
        searches.append((tuple(variables), body["limit"]))
        if variables == ["tas", "tos"]:
            features = [
                _feature("tas", "tas"),
                _feature("tos", "tos", realm="ocean"),
            ]
        elif set(variables) == {"areacella", "sftlf"}:
            assert body["limit"] == 16
            features = [
                _feature(
                    "areacella-piControl",
                    "areacella",
                    experiment="piControl",
                    with_file=True,
                ),
                _feature("sftlf", "sftlf", with_file=True),
                _feature("areacella", "areacella", with_file=True),
            ]
        elif set(variables) == {"areacello", "sftof"}:
            assert body["limit"] == 16
            features = [
                _feature("sftof", "sftof", realm="ocean", with_file=True),
                _feature("areacello", "areacello", realm="ocean", with_file=True),
            ]
        else:
            raise AssertionError(f"Unexpected variable search: {variables}")
        return httpx.Response(200, json={"numberMatched": len(features), "features": features})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await ESGFStacClient(node="west", http_client=http).search(
            Query(
                project="cmip7",
                variable_id=["tas", "tos"],
                with_cell_measures=True,
            )
        )

    # Two domains previously required four ancillary searches in addition to the primary search.
    assert len(searches) == 3
    assert Counter(variables for variables, _ in searches) == {
        ("tas", "tos"): 1,
        ("areacella", "sftlf"): 1,
        ("areacello", "sftof"): 1,
    }
    assert [dataset.id for dataset in result.datasets] == [
        "tas",
        "tos",
        "areacella",
        "sftlf",
        "areacello",
        "sftof",
    ]
    assert result.notices == [
        "Attached 4 cell-measure/ancillary dataset(s): "
        "areacella, areacello, sftlf, sftof (--with-cell-measures)."
    ]


@pytest.mark.parametrize("status", [200, 429, 503])
async def test_cell_measure_empty_or_unavailable_stops_after_batch(status: int) -> None:
    searches = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal searches
        assert request.url.path == "/search"
        searches += 1
        variables = _requested_variables(json.loads(request.content))
        if variables == ["tas"]:
            return httpx.Response(
                200,
                json={"numberMatched": 1, "features": [_feature("tas", "tas")]},
            )
        assert set(variables) <= {"areacella", "sftlf"}
        return httpx.Response(status, json={"features": [], "numberMatched": 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await ESGFStacClient(node="west", http_client=http).search(
            Query(
                project="cmip7",
                variable_id=["tas"],
                with_cell_measures=True,
            )
        )

    assert searches == 2
    assert [dataset.id for dataset in result.datasets] == ["tas"]
    expected = ["Some cell-measure lookups failed (M1:areacella, M1:sftlf)."]
    assert result.notices == ([] if status == 200 else expected)


async def test_complete_partition_searches_are_bounded_and_ordered() -> None:
    active = 0
    max_active = 0
    requested_pairs = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active
        body = json.loads(request.content)
        experiment = _filter_value(body.get("filter"), "cmip7:experiment_id")
        variable = _filter_value(body.get("filter"), "cmip7:variable_id")
        requested_pairs.append((experiment, variable))
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.001)
        active -= 1
        return httpx.Response(
            200,
            json={
                "numberMatched": 1,
                "features": [
                    _feature(
                        f"{experiment}-{variable}",
                        variable,
                        experiment=experiment,
                    )
                ],
            },
        )

    query = Query(
        project="cmip7",
        experiment_id=["historical", "piControl", "esm-hist"],
        variable_id=["tos", "tas"],
        require_complete=True,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await ESGFStacClient(node="west", http_client=http).search(query)

    expected_pairs = [
        (experiment, variable)
        for experiment in ["esm-hist", "historical", "piControl"]
        for variable in ["tas", "tos"]
    ]
    assert len(requested_pairs) == 6
    assert max_active == 4
    assert [dataset.id for dataset in result.datasets] == [
        f"{experiment}-{variable}" for experiment, variable in expected_pairs
    ]
    assert result.total_matched == 6


async def test_cell_measure_supplement_finds_other_node_after_skewed_page():
    requests = []

    def handler(request):
        body = json.loads(request.content)
        variables = _requested_variables(body)
        host = request.url.host
        requests.append((host, variables))
        if variables == ["tas"]:
            features = [_feature("tas", "tas")]
        elif variables == ["areacella", "sftlf"]:
            features = [_feature(f"area-{i}", "areacella", with_file=True) for i in range(16)]
        elif variables == ["sftlf"] and host == "discovery.east.esgf.io":
            features = [_feature("land", "sftlf", with_file=True)]
        else:
            features = []
        return httpx.Response(200, json={"features": features, "numberMatched": len(features)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await ESGFStacClient(http_client=http).search(
            Query(project="cmip7", variable_id=["tas"], with_cell_measures=True)
        )
    assert [d.id for d in result.datasets] == ["tas", "area-0", "land"]
    assert requests[2:] == [
        ("discovery.west.esgf.io", ["sftlf"]),
        ("discovery.east.esgf.io", ["sftlf"]),
    ]
