"""Tests for D01–D07 CMIP7 continuous release support."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx

from cmipget.discovery.catalog import (
    CatalogCache,
    SubscriptionStore,
    classify_terms,
    diff_snapshots,
    load_cv,
    query_offline_cache,
    sync_cv,
)
from cmipget.discovery.semantics import resolve_natural_terms
from cmipget.models import DatasetRecord, Query, SearchResult


def _ds(
    ds_id: str,
    *,
    project: str = "cmip7",
    institution: str = "CSIRO",
    source: str = "ACCESS-ESM1-6",
    experiment: str = "historical",
    variable: str = "tas",
    version: str = "v20261201",
) -> DatasetRecord:
    return DatasetRecord(
        id=ds_id,
        project=project,  # type: ignore[arg-type]
        institution_id=institution,
        source_id=source,
        experiment_id=experiment,
        variable_id=variable,
        frequency="mon",
        realm=["atmos"],
        variant_label="r1i1p1f1",
        grid_label="gn",
        version=version,
    )


async def test_d01_d02_catalog_cache_isolation_ttl_refresh_and_stale_fallback(
    tmp_path: Path,
) -> None:
    """D01/D02: Isolated cache reuse, 6h TTL expiry, active refresh, stale fallback on failure."""
    cache = CatalogCache(cache_dir=tmp_path, ttl_seconds=6 * 3600)
    q1 = Query(project="cmip7", variable_id=["tas"])
    q2 = Query(project="cmip7", variable_id=["pr"])
    calls = 0

    async def fetcher(q: Query) -> SearchResult:
        nonlocal calls
        calls += 1
        return SearchResult(
            query=q,
            datasets=[_ds(f"cmip7.{q.variable_id[0]}.v{calls}", variable=q.variable_id[0])],
            total_matched=1,
            returned=1,
        )

    # First fetch populates cache; second reuses without calling fetcher
    s1 = await cache.get_or_fetch(q1, fetcher, node="west")
    assert s1["cached"] is False and s1["stale"] is False and calls == 1
    s1_again = await cache.get_or_fetch(q1, fetcher, node="west")
    assert s1_again["cached"] is True and s1_again["stale"] is False and calls == 1

    # Different filter or node is isolated
    s2 = await cache.get_or_fetch(q2, fetcher, node="west")
    assert s2["cached"] is False and calls == 2
    s1_east = await cache.get_or_fetch(q1, fetcher, node="east")
    assert s1_east["cached"] is False and calls == 3

    # Expire snapshot (>6h) and fail refresh -> stale snapshot preserved with refresh_error
    snap_path = cache._path("cmip7", "west", q1)
    raw = json.loads(snap_path.read_text(encoding="utf-8"))
    raw["fetched_ts"] = time.time() - (7 * 3600)
    snap_path.write_text(json.dumps(raw), encoding="utf-8")

    async def failing_fetcher(_q: Query) -> SearchResult:
        raise RuntimeError("node offline")

    stale = await cache.get_or_fetch(q1, failing_fetcher, node="west")
    assert stale["cached"] is True and stale["stale"] is True
    assert "node offline" in stale["refresh_error"]
    assert stale["datasets"][0]["id"] == "cmip7.tas.v1"


def test_d03_incremental_diff_and_no_false_removals_on_incomplete_snapshot() -> None:
    """D03: Detect new models/versions; never report removals when a snapshot is incomplete."""
    q = Query(project="cmip7", variable_id=["tas"]).model_dump(mode="json")
    prev = {
        "project": "cmip7",
        "query": q,
        "complete": True,
        "fetched_at": "2026-12-25T00:00:00+00:00",
        "datasets": [
            {
                "id": "d1",
                "institution_id": "CSIRO",
                "source_id": "ACCESS-ESM1-6",
                "experiment_id": "historical",
                "variable_id": "tas",
                "version": "v20261201",
            }
        ],
    }
    curr = {
        "project": "cmip7",
        "query": q,
        "complete": True,
        "fetched_at": "2026-12-26T00:00:00+00:00",
        "datasets": [
            *prev["datasets"],
            {
                "id": "d2",
                "institution_id": "NCAR",
                "source_id": "CESM3",
                "experiment_id": "scen7-m",
                "variable_id": "tas",
                "version": "v20261226",
            },
        ],
    }
    diff = diff_snapshots(prev, curr)
    assert diff["comparable"] is True
    assert diff["added"]["institution_id"] == ["NCAR"]
    assert diff["added"]["source_id"] == ["CESM3"]
    assert diff["added"]["version"] == ["v20261226"]
    assert diff["added_dataset_ids"] == ["d2"]
    assert diff["removed_dataset_ids"] == []

    # Incomplete/sampled snapshot missing d1 MUST NOT report d1 as removed
    partial = {**curr, "complete": False, "datasets": [curr["datasets"][1]]}
    inc_diff = diff_snapshots(prev, partial)
    assert inc_diff["comparable"] is False
    assert inc_diff["removed_dataset_ids"] == []
    assert inc_diff["warnings"]


async def test_d04_cv_sync_classification_and_unknown_direct_query(tmp_path: Path) -> None:
    """D04: Sync CV with provenance, classify CV/ESGF/downloadable, keep Chinese aliases."""

    def handler(req: httpx.Request) -> httpx.Response:
        if "source_id" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "Header": {"CV_collection_version": "7.0.1"},
                    "source_id": {"ACCESS-ESM1-6": {}, "FUTURE-MODEL-X": {}},
                },
            )
        return httpx.Response(
            200, json={"Header": {"CV_collection_version": "7.0.1"}, "realm": ["atmos"]}
        )

    urls = {
        "source_id": "http://127.0.0.1/CMIP7_source_id.json",
        "realm": "http://127.0.0.1/CMIP7_realm.json",
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rec = await sync_cv("cmip7", urls=urls, cache_dir=tmp_path, http_client=client)

    assert rec["cv_version"] == "7.0.1"
    loaded = load_cv("cmip7", cache_dir=tmp_path)
    assert loaded is not None and "ACCESS-ESM1-6" in loaded["terms"]["source_id"]

    classified = classify_terms(
        "source_id",
        ["ACCESS-ESM1-6", "FUTURE-MODEL-X", "BRAND-NEW-UNLISTED"],
        cv=loaded,
        esgf_values={"ACCESS-ESM1-6", "BRAND-NEW-UNLISTED"},
        downloadable_values={"ACCESS-ESM1-6"},
    )
    by_val = {c["value"]: c for c in classified}
    assert by_val["ACCESS-ESM1-6"]["in_cv"] and by_val["ACCESS-ESM1-6"]["downloadable"]
    assert by_val["FUTURE-MODEL-X"]["in_cv"] and not by_val["FUTURE-MODEL-X"]["in_esgf"]
    unlisted = by_val["BRAND-NEW-UNLISTED"]
    assert not unlisted["in_cv"] and unlisted["direct_query_allowed"]

    # Chinese aliases still resolve directly
    resolved = resolve_natural_terms(["近地面气温", "历史试验"], project="cmip7")
    assert any(r.field == "variable_id" and "tas" in r.matches for r in resolved)


async def test_d05_subscriptions_deduplicate_and_never_auto_download(tmp_path: Path) -> None:
    """D05: Subscriptions deduplicate new releases and never trigger downloads."""
    store = SubscriptionStore(cache_dir=tmp_path)
    q = Query(project="cmip7", variable_id=["tas"])
    entry = store.add("cmip7-tas", q)
    assert entry["auto_download"] is False
    assert len(store.list()) == 1

    batches = [
        [_ds("d1")],
        [_ds("d1"), _ds("d2")],
        [_ds("d1"), _ds("d2")],
    ]
    idx = 0

    async def fetcher(query: Query) -> SearchResult:
        nonlocal idx
        ds = batches[idx]
        idx += 1
        return SearchResult(query=query, datasets=ds, total_matched=len(ds), returned=len(ds))

    r1 = await store.check(fetcher)
    assert r1[0]["new_count"] == 1 and r1[0]["auto_download"] is False
    r2 = await store.check(fetcher)
    assert r2[0]["new_count"] == 1 and r2[0]["new_datasets"][0]["id"] == "d2"
    r3 = await store.check(fetcher)
    assert r3[0]["new_count"] == 0
    assert store.remove("cmip7-tas") is True


async def test_d07_offline_cache_query_reports_coverage_and_limits(tmp_path: Path) -> None:
    """D07: Offline query reads local snapshots without network and marks online unverified."""
    cache = CatalogCache(cache_dir=tmp_path)
    q = Query(project="cmip7", variable_id=["tas"])

    async def fetcher(query: Query) -> SearchResult:
        return SearchResult(
            query=query,
            datasets=[
                _ds("cmip7.tas.1", source="ACCESS-ESM1-6"),
                _ds("cmip7.tas.2", source="CESM3"),
            ],
            total_matched=2,
            returned=2,
        )

    await cache.get_or_fetch(q, fetcher, node="west")
    off = query_offline_cache(Query(project="cmip7", source_id=["CESM3"]), cache_dir=tmp_path)
    assert off["offline"] is True
    assert off["online_downloadability_verified"] is False
    assert off["returned"] == 1 and off["datasets"][0]["id"] == "cmip7.tas.2"
    assert len(off["coverage"]) == 1 and off["coverage"][0]["node"] == "west"
    assert any("not verified" in n.lower() for n in off["notices"])
