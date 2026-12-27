from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

from cmipget import models as m
from cmipget.discovery import parsing as P

if TYPE_CHECKING:
    from cmipget.discovery.stac import ESGFStacClient

_BASE_FACETS = {a: a for a in P._SHARED_FILTER_ATTRS}
_FACET_FIELD_TO_STAC: dict[m.SingleProject, dict[str, str]] = {
    "cmip7": {
        **_BASE_FACETS,
        "branding_suffix": "variable_branding_suffix",
        "variable_branding_suffix": "variable_branding_suffix",
        "region": "region",
    },
    "cmip6": {**_BASE_FACETS, "table_id": "table_id"},
}


async def fetch_facets(
    client: ESGFStacClient,
    project: m.SingleProject,
    fields: list[str] | None = None,
    query: m.Query | None = None,
) -> m.FacetResult:
    """Resolve facets through aggregation, collection summaries, or a filtered sample."""
    requested = (
        [p.strip() for f in fields for p in f.split(",") if p.strip()]
        if fields
        else (
            ["source_id", "experiment_id", "variable_id", "frequency", "realm"]
            if project == "cmip7"
            else ["source_id", "experiment_id", "variable_id", "table_id", "frequency"]
        )
    )
    mapping, warnings, valid = _FACET_FIELD_TO_STAC[project], [], []
    for f in requested:
        if f in mapping:
            valid.append((f, mapping[f]))
        else:
            warnings.append(f"Field '{f}' is not applicable to {project} and was ignored.")
    q = query or m.Query(project=project)
    if project == "cmip7" and q.table_id:
        warnings.append("CMIP7 does not support table_id; filter by frequency and realm.")
        valid = []
    elif project == "cmip6" and (q.branding_suffix or q.region):
        warnings.append("CMIP6 does not support CMIP7-only branding_suffix or region.")
        valid = []
    if not valid:
        return m.FacetResult(
            project=project,
            node=client._node_order()[0],
            facets={},
            source="none",
            warnings=warnings,
        )
    cql = P.build_cql2_filter(q, project)
    aggs = [f"{project}_{s}_frequency" for _, s in valid]
    for node, base, col in client._iter_nodes(project, prefer_east=(project == "cmip7")):
        body: dict[str, Any] = {"collections": [col], "aggregations": aggs}
        if cql:
            body["filter-lang"], body["filter"] = "cql2-json", cql
        try:
            data = await client._request_json("POST", f"{base}/aggregate", body)
            by_n = {
                a.get("name"): a.get("buckets", [])
                for a in data.get("aggregations", [])
                if isinstance(a, dict)
            }
            if not any(n in by_n for n in aggs):
                warnings.append(f"/aggregate on {node} returned no aggregations; fallback.")
                continue
            return m.FacetResult(
                project=project,
                node=node,
                source="aggregate",
                warnings=warnings,
                facets={
                    of: [
                        m.FacetBucket(value=str(b["key"]), count=b.get("frequency"))
                        for b in by_n.get(f"{project}_{sf}_frequency", [])
                        if b.get("key") not in (None, "")
                    ]
                    for of, sf in valid
                },
            )
        except Exception as exc:
            warnings.append(f"/aggregate on {node} failed ({exc}); trying fallback.")
    applicable = P._SHARED_FILTER_ATTRS + (
        ("branding_suffix", "region") if project == "cmip7" else ("table_id",)
    )
    if not any(getattr(q, a) for a in applicable):
        sums = await client.get_summaries(project)
        return m.FacetResult(
            project=project,
            node=client._summaries_node.get(project, client._node_order()[0]),
            source="summaries",
            warnings=warnings,
            facets={
                of: [m.FacetBucket(value=v, count=None) for v in sums.get(sf, [])]
                for of, sf in valid
            },
        )
    counts: dict[str, Counter[str]] = {of: Counter() for of, _ in valid}
    feats, matched, node = await client._fetch_raw_features(
        project,
        q,
        max_items=500,
        fields_include=[f"properties.{project}:{sf}" for _, sf in valid],
    )
    if matched > len(feats):
        warnings.append(f"Facet counts sampled from {len(feats)} of {matched} datasets.")
    for feat in feats:
        props = feat.get("properties") or {}
        for of, sf in valid:
            for val in P._as_list(props.get(f"{project}:{sf}")):
                if val:
                    counts[of][val] += 1
    return m.FacetResult(
        project=project,
        node=node,
        source="search_sample",
        warnings=warnings,
        facets={
            of: [m.FacetBucket(value=k, count=c) for k, c in counts[of].most_common()]
            for of, _ in valid
        },
    )
