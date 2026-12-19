from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

import httpx

from cmipget.models import (
    USER_AGENT,
    AuditFileResult,
    AuditReport,
    DatasetRecord,
    FacetBucket,
    FacetResult,
    FileAsset,
    NodeName,
    Query,
    SearchResult,
    SingleProject,
    parse_year_range,
)
from cmipget.prober import probe_dataset_missing
from cmipget.semantics import (
    analyze_ambiguities,
    collect_semantic_hints,
    file_overlaps_years,
    filter_complete_series,
    limit_complete_groups,
    parse_filename_years,
    select_one_member,
)
from cmipget.sources import (
    has_control_chars,
    is_safe_http_url,
    same_origin,
    search_solr_datasets,
)

NODES: dict[str, tuple[str, dict[SingleProject, str]]] = {
    "west": ("https://discovery.west.esgf.io", {"cmip7": "cmip7", "cmip6": "cmip6"}),
    "east": ("https://discovery.east.esgf.io", {"cmip7": "CMIP7", "cmip6": "CMIP6"}),
}

_FACET_FIELD_TO_STAC: dict[SingleProject, dict[str, str]] = {
    "cmip7": {
        "source_id": "source_id",
        "experiment_id": "experiment_id",
        "variable_id": "variable_id",
        "frequency": "frequency",
        "realm": "realm",
        "variant_label": "variant_label",
        "grid_label": "grid_label",
        "activity_id": "activity_id",
        "institution_id": "institution_id",
        "branding_suffix": "variable_branding_suffix",
        "variable_branding_suffix": "variable_branding_suffix",
        "region": "region",
    },
    "cmip6": {
        "source_id": "source_id",
        "experiment_id": "experiment_id",
        "variable_id": "variable_id",
        "frequency": "frequency",
        "realm": "realm",
        "variant_label": "variant_label",
        "grid_label": "grid_label",
        "activity_id": "activity_id",
        "institution_id": "institution_id",
        "table_id": "table_id",
    },
}

_SHARED_FILTER_ATTRS = (
    "source_id",
    "experiment_id",
    "variable_id",
    "frequency",
    "realm",
    "variant_label",
    "grid_label",
    "activity_id",
    "institution_id",
)

_OCEAN_REALMS = {"ocean", "ocnBgchem", "seaIce"}
_ATMOS_REALMS = {"atmos", "land", "aerosol", "atmosChem", "landIce"}
_MAX_JSON_BYTES = 32 * 1024 * 1024
_DT_YEAR_RE = re.compile(r"^\s*(\d{4})\b")


def _valid_nonneg_int(val: Any) -> int | None:
    if (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(val)
        and val >= 0
    ):
        return int(val)
    return None


def _is_valid_stac_item_id(item_id: str) -> bool:
    return bool(
        item_id
        and item_id not in (".", "..")
        and "/" not in item_id
        and "\\" not in item_id
        and not has_control_chars(item_id)
    )


def _parse_dt_year(dt: str | None) -> int | None:
    if not dt:
        return None
    m = _DT_YEAR_RE.match(dt)
    return int(m.group(1)) if m else None


def parse_multihash_sha256(checksum: str | None) -> str | None:
    """Decode STAC file:checksum multihash (1220 + 64 hex) or plain 64-char SHA-256."""
    if not checksum:
        return None
    s = checksum.strip().lower()
    if s.startswith("1220") and len(s) == 68 and all(c in "0123456789abcdef" for c in s[4:]):
        return s[4:]
    if len(s) == 64 and all(c in "0123456789abcdef" for c in s):
        return s
    return None


def _as_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x) for x in val if x is not None]
    if val is None:
        return []
    return [str(val)]


def _as_str(val: Any) -> str | None:
    if isinstance(val, list):
        return str(val[0]) if val else None
    return str(val) if val is not None else None


def build_cql2_filter(query: Query, project: SingleProject) -> dict[str, Any] | None:
    """Build a STAC CQL2-JSON filter for a single CMIP project."""
    args: list[dict[str, Any]] = []
    field_map: list[tuple[str, list[str]]] = [
        ("source_id", query.source_id),
        ("experiment_id", query.experiment_id),
        ("variable_id", query.variable_id),
        ("frequency", query.frequency),
        ("realm", query.realm),
        ("variant_label", query.variant_label),
        ("grid_label", query.grid_label),
        ("activity_id", query.activity_id),
        ("institution_id", query.institution_id),
    ]
    if project == "cmip7":
        field_map.extend(
            [
                ("variable_branding_suffix", query.branding_suffix),
                ("region", query.region),
            ]
        )
    else:
        field_map.append(("table_id", query.table_id))

    for stac_field, values in field_map:
        if not values:
            continue
        prop = {"property": f"{project}:{stac_field}"}
        if len(values) == 1:
            args.append({"op": "=", "args": [prop, values[0]]})
        else:
            args.append({"op": "in", "args": [prop, values]})

    if query.latest:
        args.append({"op": "=", "args": [{"property": "latest"}, True]})
    if not query.retracted:
        args.append({"op": "=", "args": [{"property": "retracted"}, False]})

    if not args:
        return None
    if len(args) == 1:
        return args[0]
    return {"op": "and", "args": args}


def parse_stac_feature(
    feature: dict[str, Any],
    project: SingleProject,
    node_name: str,
) -> DatasetRecord:
    """Convert a raw ESGF-NG STAC feature dict into a DatasetRecord."""
    props = feature.get("properties") or {}
    if not isinstance(props, dict):
        props = {}
    pfx = f"{project}:"
    files: list[FileAsset] = []
    globus_url: str | None = None
    kerchunk_url: str | None = None

    assets = feature.get("assets") or {}
    if isinstance(assets, dict):
        for key, asset in assets.items():
            if (
                not isinstance(asset, dict)
                or not isinstance(key, str)
                or has_control_chars(key)
                or "/" in key
                or "\\" in key
                or key in (".", "..")
                or any(c.isspace() for c in key)
            ):
                continue
            href = asset.get("href")
            if not is_safe_http_url(href):
                continue
            proto = asset.get("protocol")
            if key == "globus" or proto == "globus":
                if not globus_url:
                    globus_url = str(href)
                continue
            if proto == "kerchunk" or asset.get("type") == "application/kerchunk":
                if not kerchunk_url:
                    kerchunk_url = str(href)
                continue
            if not key.endswith(".nc") or ".." in key:
                continue

            alt_urls: list[str] = []
            alt_map = asset.get("alternate")
            if isinstance(alt_map, dict):
                for alt in alt_map.values():
                    if isinstance(alt, dict):
                        ahref = alt.get("href")
                        if is_safe_http_url(ahref) and ahref != href and ahref not in alt_urls:
                            alt_urls.append(str(ahref))

            yr_range = parse_filename_years(key)
            files.append(
                FileAsset(
                    filename=key,
                    href=str(href),
                    alternate_urls=alt_urls,
                    size_bytes=_valid_nonneg_int(asset.get("file:size")),
                    sha256=parse_multihash_sha256(_as_str(asset.get("file:checksum"))),
                    local_path=_as_str(asset.get("file:local_path")),
                    tracking_id=_as_str(asset.get(f"{pfx}tracking_id")),
                    node=_as_str(asset.get("alternate:name")),
                    start_year=yr_range[0] if yr_range else None,
                    end_year=yr_range[1] if yr_range else None,
                )
            )

    return DatasetRecord(
        id=str(feature.get("id", "")),
        project=project,
        source_id=_as_str(props.get(f"{pfx}source_id")),
        experiment_id=_as_str(props.get(f"{pfx}experiment_id")),
        variable_id=_as_str(props.get(f"{pfx}variable_id")),
        branding_suffix=_as_str(props.get(f"{pfx}variable_branding_suffix")),
        branded_name=_as_str(props.get(f"{pfx}variable_branded_name")),
        table_id=_as_str(props.get(f"{pfx}table_id")),
        frequency=_as_str(props.get(f"{pfx}frequency")),
        realm=_as_list(props.get(f"{pfx}realm")),
        region=_as_str(props.get(f"{pfx}region")),
        variant_label=_as_str(props.get(f"{pfx}variant_label")),
        grid_label=_as_str(props.get(f"{pfx}grid_label")),
        activity_id=_as_list(props.get(f"{pfx}activity_id")),
        institution_id=_as_str(props.get(f"{pfx}institution_id")),
        version=_as_str(props.get("version")),
        start_datetime=_as_str(props.get("start_datetime")),
        end_datetime=_as_str(props.get("end_datetime")),
        total_size_bytes=_valid_nonneg_int(props.get("size")),
        files=files,
        globus_url=globus_url,
        kerchunk_url=kerchunk_url,
        pid=_as_str(props.get(f"{pfx}pid")),
        discovery_node=node_name,
    )


def _apply_dataset_years_precheck(
    records: list[DatasetRecord], year_range: tuple[int, int] | None
) -> list[DatasetRecord]:
    if year_range is None:
        return records
    kept: list[DatasetRecord] = []
    for rec in records:
        sy = _parse_dt_year(rec.start_datetime)
        ey = _parse_dt_year(rec.end_datetime)
        if (
            sy is not None
            and ey is not None
            and sy <= ey
            and not file_overlaps_years((sy, ey), year_range)
        ):
            continue
        kept.append(rec)
    return kept


def _apply_years_filter(
    records: list[DatasetRecord], year_range: tuple[int, int] | None
) -> list[DatasetRecord]:
    if year_range is None:
        return records
    filtered: list[DatasetRecord] = []
    for rec in records:
        if not rec.files:
            sy = _parse_dt_year(rec.start_datetime)
            ey = _parse_dt_year(rec.end_datetime)
            if sy is not None and ey is not None and sy <= ey:
                if file_overlaps_years((sy, ey), year_range):
                    filtered.append(rec)
                continue
            filtered.append(rec)
            continue
        kept = [
            f
            for f in rec.files
            if file_overlaps_years(
                (f.start_year, f.end_year)
                if f.start_year is not None and f.end_year is not None
                else None,
                year_range,
            )
        ]
        if kept:
            total_sz = (
                sum(f.size_bytes or 0 for f in kept)
                if all(f.size_bytes is not None for f in kept)
                else None
            )
            filtered.append(rec.model_copy(update={"files": kept, "total_size_bytes": total_sz}))
    return filtered


def _merge_dataset_records(
    stac_records: list[DatasetRecord], solr_records: list[DatasetRecord]
) -> tuple[list[DatasetRecord], int, int]:
    """Merge Solr CMIP6 records into STAC records by ID or facet key without duplicating."""

    def _fkey(d: DatasetRecord) -> tuple[str, ...] | None:
        vals = (
            d.source_id,
            d.experiment_id,
            d.variant_label,
            d.table_id,
            d.variable_id,
            d.grid_label,
            d.version,
        )
        return tuple(str(v) for v in vals) if all(vals) else None

    merged = list(stac_records)
    by_id = {d.id: d for d in merged if d.id}
    by_key = {k: d for d in merged if (k := _fkey(d)) is not None}
    added_ds = merged_rep = 0

    for s_ds in solr_records:
        target = by_id.get(s_ds.id) or (by_key.get(k) if (k := _fkey(s_ds)) else None)
        if target is None:
            merged.append(s_ds)
            if s_ds.id:
                by_id[s_ds.id] = s_ds
            if (k := _fkey(s_ds)) is not None:
                by_key[k] = s_ds
            added_ds += 1
            continue
        fmap = {f.filename: f for f in target.files}
        for sf in s_ds.files:
            tf = fmap.get(sf.filename)
            if tf is None:
                target.files.append(sf)
                fmap[sf.filename] = sf
                continue
            if tf.sha256 and sf.sha256 and tf.sha256.lower() != sf.sha256.lower():
                continue
            if tf.size_bytes and sf.size_bytes and tf.size_bytes != sf.size_bytes:
                continue
            seen = {tf.href, *tf.alternate_urls}
            for u in (sf.href, *sf.alternate_urls):
                if u not in seen:
                    tf.alternate_urls.append(u)
                    seen.add(u)
                    merged_rep += 1
            tf.sha256 = tf.sha256 or sf.sha256
            tf.size_bytes = tf.size_bytes if tf.size_bytes is not None else sf.size_bytes
            tf.tracking_id = tf.tracking_id or sf.tracking_id
            tf.local_path = tf.local_path or sf.local_path
    return merged, added_ds, merged_rep


class ESGFStacClient:
    """Async ESGF-NG STAC client with West/East discovery failover."""

    def __init__(
        self,
        *,
        node: NodeName = "auto",
        proxy: str | None = None,
        timeout: float = 20.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.node = node
        self.proxy = proxy
        self.timeout = timeout
        self._owns_client = http_client is None
        self.discovery_health: dict[str, dict[str, int]] = {}
        self._client = http_client
        self._summaries_cache: dict[SingleProject, dict[str, list[str]]] = {}
        self._replicas: dict[str, tuple[float, DatasetRecord]] = {}
        self._replica_locks: dict[str, asyncio.Lock] = {}
        self._summaries_node: dict[SingleProject, str] = {}
        self._summaries_locks: dict[SingleProject, asyncio.Lock] = {}

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                proxy=self.proxy,
                timeout=httpx.Timeout(self.timeout),
                follow_redirects=False,
                headers={"User-Agent": USER_AGENT},
            )
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> ESGFStacClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _node_order(self, prefer_east: bool = False) -> list[str]:
        if self.node in ("west", "east"):
            return [self.node]
        return ["east", "west"] if prefer_east else ["west", "east"]

    async def _request_json(
        self, method: str, url: str, json_body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        stats = self.discovery_health.setdefault(
            "stac:" + str(httpx.URL(url).host), {"ok": 0, "failed": 0}
        )
        try:
            data = await self._fetch_json(method, url, json_body)
        except Exception:
            stats["failed"] += 1
            raise
        stats["ok"] += 1
        return data

    async def _fetch_json(
        self,
        method: str,
        url: str,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cur_method = method
        cur_url = url
        cur_body = json_body
        client = self._get_client()
        for _ in range(4):
            async with client.stream(
                cur_method, cur_url, json=cur_body, follow_redirects=False
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        raise RuntimeError(f"Redirect without Location from {cur_url}")
                    nxt = urljoin(cur_url, loc)
                    if not is_safe_http_url(nxt) or not same_origin(nxt, url):
                        raise RuntimeError(f"Refusing cross-origin or unsafe redirect: {nxt}")
                    if resp.status_code in (301, 302, 303) and cur_method == "POST":
                        cur_method = "GET"
                        cur_body = None
                    cur_url = nxt
                    continue
                resp.raise_for_status()
                buf = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    buf.extend(chunk)
                    if len(buf) > _MAX_JSON_BYTES:
                        raise ValueError(
                            f"STAC JSON response exceeded {_MAX_JSON_BYTES} bytes: {cur_url}"
                        )
                data = json.loads(bytes(buf))
                if not isinstance(data, dict):
                    raise ValueError(
                        f"Expected JSON object from {cur_url}, got {type(data).__name__}"
                    )
                return data
        raise RuntimeError(f"Too many redirects from {url}")

    async def get_summaries(self, project: SingleProject) -> dict[str, list[str]]:
        if project in self._summaries_cache:
            return self._summaries_cache[project]
        lock = self._summaries_locks.setdefault(project, asyncio.Lock())
        async with lock:
            if project in self._summaries_cache:
                return self._summaries_cache[project]
            last_err: Exception | None = None
            pfx = f"{project}:"
            for node_name in self._node_order():
                base_url, cols = NODES[node_name]
                col_id = cols[project]
                try:
                    data = await self._request_json("GET", f"{base_url}/collections/{col_id}")
                    out: dict[str, list[str]] = {}
                    for k, v in (data.get("summaries") or {}).items():
                        if isinstance(v, list):
                            clean_key = k[len(pfx) :] if k.startswith(pfx) else k
                            out[clean_key] = [str(item) for item in v if item != ""]
                    self._summaries_cache[project] = out
                    self._summaries_node[project] = node_name
                    return out
                except Exception as exc:
                    last_err = exc
            raise RuntimeError(
                f"Failed to fetch STAC summaries for {project}: {last_err}"
            ) from last_err

    async def facets(
        self,
        project: SingleProject,
        fields: list[str] | None = None,
        query: Query | None = None,
    ) -> FacetResult:
        requested = (
            [p.strip() for f in fields for p in f.split(",") if p.strip()]
            if fields
            else (
                ["source_id", "experiment_id", "variable_id", "frequency", "realm"]
                if project == "cmip7"
                else ["source_id", "experiment_id", "variable_id", "table_id", "frequency"]
            )
        )
        mapping = _FACET_FIELD_TO_STAC[project]
        warnings: list[str] = []
        valid_pairs: list[tuple[str, str]] = []
        for f in requested:
            if f in mapping:
                valid_pairs.append((f, mapping[f]))
            else:
                warnings.append(f"Field '{f}' is not applicable to {project} and was ignored.")

        q = query or Query(project=project)
        if project == "cmip7" and q.table_id:
            warnings.append(
                "CMIP7 does not support table_id; filter by frequency and realm instead."
            )
            return FacetResult(
                project=project,
                node=self._node_order()[0],
                facets={},
                source="none",
                warnings=warnings,
            )
        if project == "cmip6" and (q.branding_suffix or q.region):
            warnings.append("CMIP6 does not support CMIP7-only branding_suffix or region.")
            return FacetResult(
                project=project,
                node=self._node_order()[0],
                facets={},
                source="none",
                warnings=warnings,
            )

        if not valid_pairs:
            return FacetResult(
                project=project,
                node=self._node_order()[0],
                facets={},
                source="none",
                warnings=warnings,
            )

        cql_filter = build_cql2_filter(q, project)
        agg_names = [f"{project}_{stac_f}_frequency" for _, stac_f in valid_pairs]

        for node_name in self._node_order(prefer_east=(project == "cmip7")):
            base_url, cols = NODES[node_name]
            body: dict[str, Any] = {"collections": [cols[project]], "aggregations": agg_names}
            if cql_filter:
                body["filter-lang"] = "cql2-json"
                body["filter"] = cql_filter
            try:
                data = await self._request_json("POST", f"{base_url}/aggregate", body)
                by_name = {
                    a.get("name"): a.get("buckets", [])
                    for a in data.get("aggregations", [])
                    if isinstance(a, dict)
                }
                if valid_pairs and not any(name in by_name for name in agg_names):
                    warnings.append(
                        f"/aggregate on {node_name} returned no matching aggregations; "
                        "trying fallback."
                    )
                    continue
                facets_out: dict[str, list[FacetBucket]] = {}
                for orig_f, stac_f in valid_pairs:
                    buckets = by_name.get(f"{project}_{stac_f}_frequency", [])
                    facets_out[orig_f] = [
                        FacetBucket(value=str(b["key"]), count=b.get("frequency"))
                        for b in buckets
                        if b.get("key") not in (None, "")
                    ]
                return FacetResult(
                    project=project,
                    node=node_name,
                    facets=facets_out,
                    source="aggregate",
                    warnings=warnings,
                )
            except Exception as exc:
                warnings.append(f"/aggregate on {node_name} failed ({exc}); trying fallback.")

        applicable_attrs = _SHARED_FILTER_ATTRS + (
            ("branding_suffix", "region") if project == "cmip7" else ("table_id",)
        )
        has_facet_filters = any(getattr(q, attr) for attr in applicable_attrs)
        if not has_facet_filters:
            sums = await self.get_summaries(project)
            return FacetResult(
                project=project,
                node=self._summaries_node.get(project, self._node_order()[0]),
                facets={
                    orig_f: [FacetBucket(value=v, count=None) for v in sums.get(stac_f, [])]
                    for orig_f, stac_f in valid_pairs
                },
                source="summaries",
                warnings=warnings,
            )

        counts: dict[str, Counter[str]] = {orig_f: Counter() for orig_f, _ in valid_pairs}
        include_props = [f"properties.{project}:{stac_f}" for _, stac_f in valid_pairs]
        features, matched, used_node = await self._fetch_raw_features(
            project, q, max_items=500, fields_include=include_props
        )
        if matched > len(features):
            warnings.append(
                f"Facet counts are sampled from {len(features)} of {matched} matching datasets."
            )
        for feat in features:
            props = feat.get("properties") or {}
            for orig_f, stac_f in valid_pairs:
                for val in _as_list(props.get(f"{project}:{stac_f}")):
                    if val:
                        counts[orig_f][val] += 1
        return FacetResult(
            project=project,
            node=used_node,
            facets={
                orig_f: [FacetBucket(value=k, count=c) for k, c in counts[orig_f].most_common()]
                for orig_f, _ in valid_pairs
            },
            source="search_sample",
            warnings=warnings,
        )

    async def _fetch_raw_features(
        self,
        project: SingleProject,
        query: Query,
        max_items: int,
        fields_include: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int, str]:
        cql_filter = build_cql2_filter(query, project)
        last_err: Exception | None = None
        max_pages = max(20, (max_items // 10) + 10)
        empty_node = None
        for node_name in self._node_order():
            base_url, cols = NODES[node_name]
            col_id = cols[project]
            body: dict[str, Any] = {
                "collections": [col_id],
                "limit": min(100, max_items),
            }
            if cql_filter:
                body["filter-lang"] = "cql2-json"
                body["filter"] = cql_filter
            if fields_include is not None:
                body["fields"] = {"include": fields_include, "exclude": ["assets", "geometry"]}
            try:
                features: list[dict[str, Any]] = []
                server_matched: int | None = None
                current_body = body
                seen_reqs: set[tuple[str, str, str]] = set()
                pages = 0
                next_req: tuple[str, str, dict[str, Any] | None] | None = (
                    "POST",
                    f"{base_url}/search",
                    body,
                )
                while next_req and len(features) < max_items and pages < max_pages:
                    method, url, payload = next_req
                    req_key = (
                        method,
                        url,
                        json.dumps(payload, sort_keys=True) if payload is not None else "",
                    )
                    if req_key in seen_reqs:
                        break
                    seen_reqs.add(req_key)
                    pages += 1

                    page = await self._request_json(method, url, payload)
                    if server_matched is None:
                        raw_matched = page.get("numberMatched")
                        if raw_matched is None:
                            ctx = page.get("context")
                            if isinstance(ctx, dict):
                                raw_matched = ctx.get("matched")
                        parsed_matched = _valid_nonneg_int(raw_matched)
                        if parsed_matched is not None:
                            server_matched = parsed_matched
                    batch = page.get("features")
                    if not isinstance(batch, list):
                        raise ValueError("Invalid STAC features")
                    valid_batch = [b for b in batch if isinstance(b, dict)]
                    features.extend(valid_batch)
                    if not valid_batch or len(features) >= max_items:
                        break
                    next_link = next(
                        (
                            ln
                            for ln in (page.get("links") or [])
                            if isinstance(ln, dict) and ln.get("rel") == "next"
                        ),
                        None,
                    )
                    if not next_link or not next_link.get("href"):
                        break
                    l_method = str(next_link.get("method", "GET")).upper()
                    if l_method not in ("GET", "POST"):
                        raise RuntimeError(f"Unsupported STAC pagination HTTP method: {l_method}")
                    l_href = urljoin(url, str(next_link["href"]))
                    if not is_safe_http_url(l_href) or not same_origin(l_href, base_url):
                        raise RuntimeError(f"Refusing cross-origin STAC pagination link: {l_href}")
                    if l_method == "POST":
                        link_body = next_link.get("body") or {}
                        l_body = (
                            {**current_body, **link_body} if next_link.get("merge") else link_body
                        )
                        current_body = l_body
                    else:
                        l_body = None
                    next_req = (l_method, l_href, l_body)
                matched = server_matched if server_matched is not None else len(features)
                if not features and not matched:
                    empty_node = node_name
                    continue
                return features[:max_items], matched, node_name
            except Exception as exc:
                last_err = exc
        if empty_node:
            return [], 0, empty_node
        raise RuntimeError(
            f"STAC search failed on all nodes for {project}: {last_err}"
        ) from last_err

    async def _probe_records(self, records: list[DatasetRecord]) -> list[DatasetRecord]:
        client = self._get_client()
        sem = asyncio.Semaphore(4)

        async def _probe_one(rec: DatasetRecord) -> DatasetRecord:
            async with sem:
                updated, _, _ = await probe_dataset_missing(rec, client)
                return updated

        return list(await asyncio.gather(*(_probe_one(r) for r in records)))

    async def _fetch_cell_measures(
        self,
        project: SingleProject,
        datasets: list[DatasetRecord],
    ) -> tuple[list[DatasetRecord], list[str]]:
        """Fetch matching fx/Ofx cell-measure datasets (areacello, areacella, sftof, sftlf)."""
        existing_ids = {d.id for d in datasets}
        needed: dict[
            tuple[str, str | None, str], tuple[list[str], str | None, str | None, str | None]
        ] = {}
        for ds in datasets:
            if not ds.source_id or ds.variable_id in {"areacello", "areacella", "sftof", "sftlf"}:
                continue
            realms = set(ds.realm)
            if realms & _OCEAN_REALMS or (ds.table_id or "").startswith("O"):
                domain = "ocean"
                cand_vars = ["areacello", "sftof"]
                cmip6_table = "Ofx"
            elif realms & _ATMOS_REALMS or (ds.table_id or "").startswith(("A", "L", "E")):
                domain = "atmos"
                cand_vars = ["areacella", "sftlf"]
                cmip6_table = "fx"
            else:
                continue
            key = (ds.source_id, ds.grid_label, domain)
            if key not in needed:
                needed[key] = (cand_vars, ds.experiment_id, cmip6_table, ds.region)

        if not needed:
            return [], []

        sem = asyncio.Semaphore(4)
        extra_datasets: list[DatasetRecord] = []
        seen_vars: set[str] = set()
        failed_vars: list[str] = []

        async def _query_one_var(
            source_id: str,
            grid_label: str | None,
            var_name: str,
            pref_exp: str | None,
            cmip6_table: str | None,
            pref_region: str | None,
        ) -> list[DatasetRecord]:
            async with sem:
                q_kwargs: dict[str, Any] = {
                    "project": project,
                    "source_id": [source_id],
                    "variable_id": [var_name],
                    "grid_label": [grid_label] if grid_label else [],
                    "limit": 8,
                }
                if project == "cmip7":
                    q_kwargs["frequency"] = ["fx"]
                    if pref_region:
                        q_kwargs["region"] = [pref_region]
                elif cmip6_table:
                    q_kwargs["table_id"] = [cmip6_table]
                try:
                    feats, _, node_used = await self._fetch_raw_features(
                        project, Query(**q_kwargs), max_items=8
                    )
                except Exception:
                    failed_vars.append(f"{source_id}:{var_name}")
                    return []
                parsed = [parse_stac_feature(f, project, node_used) for f in feats]
                best: DatasetRecord | None = None
                for d in parsed:
                    if not d.files or d.id in existing_ids:
                        continue
                    if best is None or (
                        d.experiment_id == pref_exp and best.experiment_id != pref_exp
                    ):
                        best = d
                return [best] if best is not None else []

        coros = [
            _query_one_var(src, grid, vname, pexp, ctbl, preg)
            for (src, grid, _dom), (vlist, pexp, ctbl, preg) in needed.items()
            for vname in vlist
        ]
        results = await asyncio.gather(*coros)
        for batch in results:
            for d in batch:
                if d.id not in existing_ids:
                    existing_ids.add(d.id)
                    extra_datasets.append(d)
                    if d.variable_id:
                        seen_vars.add(d.variable_id)

        notices: list[str] = []
        if extra_datasets:
            notices.append(
                f"Attached {len(extra_datasets)} cell-measure/ancillary dataset(s): "
                f"{', '.join(sorted(seen_vars))} (--with-cell-measures)."
            )
        if failed_vars:
            notices.append(f"Some cell-measure lookups failed ({', '.join(failed_vars[:4])}).")
        return extra_datasets, notices

    async def _fetch_complete_candidates(
        self,
        project: SingleProject,
        query: Query,
        raw_limit: int,
    ) -> tuple[list[dict[str, Any]], int, str, list[str]]:
        """Partition STAC queries across exp x var when --complete spans multiple buckets."""
        exps = sorted(set(query.experiment_id))
        vars_ = sorted(set(query.variable_id))
        combos: list[tuple[list[str], list[str]]] = []
        if exps and vars_:
            combos = [([e], [v]) for e in exps for v in vars_]
        elif len(exps) > 1:
            combos = [([e], []) for e in exps]
        elif len(vars_) > 1:
            combos = [([], [v]) for v in vars_]

        if len(combos) <= 1 or len(combos) > 12:
            notices = (
                [
                    f"--complete query spans {len(combos)} (experiment, variable) pairs (>12); "
                    "skipped bucket partitioning (narrow filters or raise --limit if needed)."
                ]
                if len(combos) > 12
                else []
            )
            feats, matched, node = await self._fetch_raw_features(
                project, query, max_items=raw_limit
            )
            return feats, matched, node, notices

        per_bucket = min(
            2000,
            max(query.limit * 10, 250) if query.one_member else max(query.limit * 4, 200),
        )
        sem = asyncio.Semaphore(4)

        async def _run_bucket(
            e_list: list[str], v_list: list[str]
        ) -> tuple[list[dict[str, Any]], int, str]:
            async with sem:
                sub_q = query.model_copy(update={"experiment_id": e_list, "variable_id": v_list})
                return await self._fetch_raw_features(project, sub_q, max_items=per_bucket)

        tasks = [asyncio.create_task(_run_bucket(e, v)) for e, v in combos]
        try:
            bucket_results = list(await asyncio.gather(*tasks))
        except BaseException:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        merged: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        total_matched = 0
        node_used = self._node_order()[0]
        for feats, b_matched, b_node in bucket_results:
            node_used = b_node
            total_matched += b_matched
            for feat in feats:
                fid = str(feat.get("id") or "")
                if fid and fid in seen_ids:
                    continue
                if fid:
                    seen_ids.add(fid)
                merged.append(feat)
        return merged, total_matched, node_used, []

    async def _search_single(
        self,
        project: SingleProject,
        query: Query,
    ) -> tuple[list[DatasetRecord], list[DatasetRecord], int, str | None, list[str]]:
        if project == "cmip7" and query.table_id:
            return [], [], 0, None, []
        if project == "cmip6" and (query.branding_suffix or query.region):
            return [], [], 0, None, []

        raw_limit = (
            min(5000, max(query.limit * 4, 100))
            if (query.one_member or query.require_complete)
            else query.limit
        )
        notices: list[str] = []
        if project == "cmip7" and query.solr_search and query.project == "cmip7":
            notices.append("--solr-search applies to CMIP6 only; ignored for CMIP7.")

        features: list[dict[str, Any]] = []
        failures = sum(s["failed"] for s in self.discovery_health.values())
        targeted = bool(query.source_id and query.variable_id)
        total_matched, node_name, stac_exc = 0, None, None
        try:
            if query.require_complete:
                (
                    features,
                    total_matched,
                    node_name,
                    c_fetch_notices,
                ) = await self._fetch_complete_candidates(project, query, raw_limit)
                notices.extend(c_fetch_notices)
            else:
                features, total_matched, node_name = await self._fetch_raw_features(
                    project, query, max_items=raw_limit
                )
        except Exception as exc:
            if project != "cmip6" or not (query.solr_search or targeted):
                raise
            stac_exc = exc
            notices.append(f"STAC search failed ({exc}); falling back to CMIP6 Solr discovery.")

        if not features and sum(s["failed"] for s in self.discovery_health.values()) > failures:
            notices.append("Some discovery requests failed. Empty results are inconclusive.")
        node_fallback = node_name or self._node_order()[0]
        records = [parse_stac_feature(f, project, node_fallback) for f in features]
        if project == "cmip6" and (query.solr_search or (targeted and not records)):
            solr_recs, solr_notes = await search_solr_datasets(
                query,
                proxy=self.proxy,
                timeout=max(self.timeout, 15.0),
                max_files=max(raw_limit * 10, 2000),
                health=self.discovery_health,
                http_client=self._get_client(),
            )
            notices.extend(solr_notes)
            if solr_recs:
                records, added_ds, merged_rep = _merge_dataset_records(records, solr_recs)
                total_matched = (
                    len(records) if stac_exc else max(total_matched + added_ds, len(records))
                )
                notices.append(
                    f"CMIP6 Solr joint discovery added {added_ds} dataset(s) and merged "
                    f"{merged_rep} replica(s)."
                )
                node_name = node_name or "solr"
            elif stac_exc is not None:
                raise stac_exc
            else:
                notices.append("CMIP6 Solr joint discovery returned no usable datasets.")
        year_range = parse_year_range(query.years)

        if year_range is None:
            if query.require_complete:
                records, c_notices = filter_complete_series(query, records)
                notices.extend(c_notices)
                if query.one_member:
                    records = select_one_member(records, by_model_group=True)
                records, lim_notices = limit_complete_groups(records, query.limit)
                notices.extend(lim_notices)
            else:
                if query.one_member:
                    records = select_one_member(records)
                records = records[: query.limit]
            if query.probe_missing and records:
                records = await self._probe_records(records)
        else:
            if query.probe_missing and records:
                pre_filtered = _apply_dataset_years_precheck(records, year_range)
                max_probe = max(query.limit * 2, 40)
                if len(pre_filtered) > max_probe:
                    notices.append(
                        f"Capped --probe-missing pre-filter probing to {max_probe} of "
                        f"{len(pre_filtered)} candidate datasets."
                    )
                    probed_head = await self._probe_records(pre_filtered[:max_probe])
                    records = [*probed_head, *pre_filtered[max_probe:]]
                else:
                    records = await self._probe_records(pre_filtered)
            records = _apply_years_filter(records, year_range)
            if query.require_complete:
                records, c_notices = filter_complete_series(query, records)
                notices.extend(c_notices)
                if query.one_member:
                    records = select_one_member(records, by_model_group=True)
                records, lim_notices = limit_complete_groups(records, query.limit)
                notices.extend(lim_notices)
            else:
                if query.one_member:
                    records = select_one_member(records)
                records = records[: query.limit]

        ancillary: list[DatasetRecord] = []
        if query.with_cell_measures and records:
            ancillary, anc_notices = await self._fetch_cell_measures(project, records)
            notices.extend(anc_notices)

        return records, ancillary, total_matched, node_name, notices

    async def search(self, query: Query) -> SearchResult:
        targets: list[SingleProject] = (
            ["cmip7", "cmip6"] if query.project == "all" else [query.project]
        )
        primary_datasets: list[DatasetRecord] = []
        ancillary_datasets: list[DatasetRecord] = []
        total_matched = 0
        nodes_used: list[str] = []
        hints = []
        notices: list[str] = []

        for proj in targets:
            prim, anc, matched, node_name, p_notices = await self._search_single(proj, query)
            primary_datasets.extend(prim)
            ancillary_datasets.extend(anc)
            total_matched += matched
            notices.extend(p_notices)
            if node_name and node_name not in nodes_used:
                nodes_used.append(node_name)
            if (
                proj == "cmip6"
                and "solr" not in nodes_used
                and any("CMIP6 Solr joint discovery" in n for n in p_notices)
            ):
                nodes_used.append("solr")

            has_cross_gen = (proj == "cmip7" and bool(query.table_id)) or (
                proj == "cmip6" and bool(query.branding_suffix or query.region)
            )
            if matched == 0 or has_cross_gen:
                try:
                    sums = await self.get_summaries(proj)
                except Exception:
                    sums = None
                hints.extend(collect_semantic_hints(query, proj, sums))

        if query.project == "all" and len(primary_datasets) > query.limit:
            if query.require_complete:
                primary_datasets, lim_notices = limit_complete_groups(primary_datasets, query.limit)
                notices.extend(lim_notices)
            else:
                primary_datasets = primary_datasets[: query.limit]
            kept_keys = {(d.project, d.source_id, d.grid_label) for d in primary_datasets}
            ancillary_datasets = [
                a for a in ancillary_datasets if (a.project, a.source_id, a.grid_label) in kept_keys
            ]

        warnings = analyze_ambiguities(query, primary_datasets)
        all_datasets = [*primary_datasets, *ancillary_datasets]
        total_cat_added = sum(
            1 for r in all_datasets for f in r.files if f.source == "catalog_probe"
        )
        total_guessed_added = sum(1 for r in all_datasets for f in r.files if f.source == "guessed")
        if total_cat_added > 0:
            notices.append(
                f"Probed {total_cat_added} unindexed file(s) via THREDDS catalog.xml "
                "(source='catalog_probe', sha256=null, not verified against STAC retraction)."
            )
        if total_guessed_added > 0:
            notices.append(
                f"Probed {total_guessed_added} unindexed file(s) via time-gap guessing "
                "(source='guessed', sha256=null, not verified against STAC retraction)."
            )

        return SearchResult(
            query=query,
            total_matched=total_matched,
            returned=len(all_datasets),
            datasets=all_datasets,
            warnings=warnings,
            hints=hints,
            notices=notices,
            discovery_nodes=nodes_used,
        )

    async def lookup_replica_urls(
        self,
        project: SingleProject,
        item_id: str,
        filename: str,
        exclude_urls: set[str] | None = None,
        *,
        pid: str | None = None,
        expected_sha256: str | None = None,
        expected_size: int | None = None,
    ) -> list[str]:
        """Look up alternate download URLs across West/East STAC nodes (and PID fallback)."""

        def matches(f: FileAsset):
            return (
                f.filename == filename
                and (not expected_size or not f.size_bytes or expected_size == f.size_bytes)
                and (
                    not expected_sha256
                    or not f.sha256
                    or expected_sha256.lower() == f.sha256.lower()
                )
            )

        seen = set(exclude_urls or set())
        urls: list[str] = []
        if _is_valid_stac_item_id(item_id):
            encoded_id = quote(item_id, safe="")
            for node_name in self._node_order():
                base_url, cols = NODES[node_name]
                col_id = cols[project]
                try:
                    url = f"{base_url}/collections/{col_id}/items/{encoded_id}"
                    async with self._replica_locks.setdefault(url, asyncio.Lock()):
                        cached = self._replicas.get(url)
                        if cached and cached[0] > time.monotonic():
                            rec = cached[1]
                        else:
                            feat = await self._request_json("GET", url)
                            props = feat.get("properties")
                            if isinstance(props, dict) and props.get("retracted") is True:
                                continue
                            rec = parse_stac_feature(feat, project, node_name)
                            if len(self._replicas) >= 64:
                                self._replicas.pop(next(iter(self._replicas)))
                            self._replicas[url] = (time.monotonic() + 60, rec)
                except Exception:
                    continue
                for f in rec.files:
                    if matches(f):
                        for u in [f.href, *f.alternate_urls]:
                            if u not in seen:
                                seen.add(u)
                                urls.append(u)

        if not urls and pid:
            for node_name in self._node_order():
                base_url, cols = NODES[node_name]
                col_id = cols[project]
                body = {
                    "collections": [col_id],
                    "limit": 10,
                    "filter-lang": "cql2-json",
                    "filter": {
                        "op": "and",
                        "args": [
                            {"op": "=", "args": [{"property": f"{project}:pid"}, pid]},
                            {"op": "=", "args": [{"property": "retracted"}, False]},
                        ],
                    },
                }
                try:
                    page = await self._request_json("POST", f"{base_url}/search", body)
                    feats = page.get("features") or []
                    if not isinstance(feats, list):
                        continue
                    recs = [
                        parse_stac_feature(feat, project, node_name)
                        for feat in feats
                        if isinstance(feat, dict)
                    ]
                except Exception:
                    continue
                for rec in recs:
                    for f in rec.files:
                        if matches(f):
                            for u in [f.href, *f.alternate_urls]:
                                if u not in seen:
                                    seen.add(u)
                                    urls.append(u)
        return urls

    async def _check_dataset_status(
        self,
        project: SingleProject,
        dataset_id: str,
    ) -> tuple[str, str | None, str | None, str | None]:
        """Inspect remote STAC item status: (status, latest_dataset_id, latest_ver, msg)."""
        if not _is_valid_stac_item_id(dataset_id):
            return ("error", None, None, f"Invalid dataset_id: {dataset_id!r}")
        encoded_id = quote(dataset_id, safe="")
        found_feat: dict[str, Any] | None = None
        saw_not_found = False
        last_err: str | None = None

        for node_name in self._node_order():
            base_url, cols = NODES[node_name]
            col_id = cols[project]
            try:
                found_feat = await self._request_json(
                    "GET", f"{base_url}/collections/{col_id}/items/{encoded_id}"
                )
                break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    saw_not_found = True
                    continue
                last_err = str(exc)
            except Exception as exc:
                last_err = str(exc)

        if found_feat is None:
            if saw_not_found and last_err is None:
                return ("not_found", None, None, "Dataset ID not found on queried STAC nodes.")
            return ("error", None, None, last_err or "Failed to query STAC item.")

        props = found_feat.get("properties") or {}
        if not isinstance(props, dict):
            return ("error", None, None, "Invalid STAC item properties.")
        if props.get("retracted") is True:
            return ("retracted", None, None, "Dataset was retracted.")
        if props.get("latest") is True:
            return ("current", dataset_id, _as_str(props.get("version")), None)

        if props.get("latest") is not False:
            return ("error", None, None, "STAC did not confirm whether this version is current.")

        rec = parse_stac_feature(found_feat, project, self._node_order()[0])
        latest_q = Query(
            project=project,
            source_id=[rec.source_id] if rec.source_id else [],
            experiment_id=[rec.experiment_id] if rec.experiment_id else [],
            variable_id=[rec.variable_id] if rec.variable_id else [],
            frequency=[rec.frequency] if rec.frequency else [],
            variant_label=[rec.variant_label] if rec.variant_label else [],
            grid_label=[rec.grid_label] if rec.grid_label else [],
            activity_id=rec.activity_id,
            institution_id=[rec.institution_id] if rec.institution_id else [],
            branding_suffix=[rec.branding_suffix] if rec.branding_suffix else [],
            region=[rec.region] if rec.region else [],
            table_id=[rec.table_id] if rec.table_id else [],
            latest=True,
            retracted=False,
            limit=1,
        )
        try:
            feats, _, _ = await self._fetch_raw_features(project, latest_q, max_items=1)
            if feats:
                lprops = feats[0].get("properties") or {}
                return (
                    "superseded",
                    str(feats[0].get("id") or ""),
                    _as_str(lprops.get("version")) if isinstance(lprops, dict) else None,
                    "A newer non-retracted dataset version is published.",
                )
        except Exception:
            pass
        return (
            "superseded",
            None,
            None,
            "Dataset is marked latest=false; replacement lookup inconclusive.",
        )

    async def _solr_latest(self, dataset_id: str) -> tuple[DatasetRecord | None, str | None]:
        """Look up the exact CMIP6 series, including institution, member and grid."""
        series, _, version = dataset_id.rpartition(".")
        if not re.fullmatch(r"CMIP6(?:\.[A-Za-z0-9_-]+){8}", series) or not re.fullmatch(
            r"v[0-9]{1,16}", version
        ):
            return None, None
        _, activity, institution, model, experiment, member, table, variable, grid = series.split(
            "."
        )
        query = Query(
            project="cmip6",
            activity_id=[activity],
            institution_id=[institution],
            source_id=[model],
            experiment_id=[experiment],
            variant_label=[member],
            table_id=[table],
            variable_id=[variable],
            grid_label=[grid],
        )
        records, notes = await search_solr_datasets(
            query,
            http_client=self._get_client(),
            timeout=self.timeout,
            health=self.discovery_health,
        )
        matches = [
            r
            for r in records
            if r.id.rpartition(".")[0] == series
            and re.fullmatch(r"v[0-9]{1,16}", r.id.rpartition(".")[2])
        ]
        if len(matches) > 1:
            return None, "Solr reports conflicting latest versions."
        if not matches:
            return None, " ".join(notes) or None
        latest = matches[0]
        if latest.id != dataset_id and int(latest.id.rsplit(".v", 1)[1]) <= int(version[1:]):
            return None, "Solr cannot confirm this version or a newer one."
        return latest, None

    async def audit_manifest(self, target: str | Any) -> AuditReport:
        """Audit manifest.json entries against STAC with CMIP6 Solr fallback."""
        p = Path(target).expanduser().resolve()
        manifest_path = p / "manifest.json" if p.is_dir() else p
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Manifest not found: {manifest_path}")
        raw_text = await asyncio.to_thread(manifest_path.read_text, encoding="utf-8")
        data = json.loads(raw_text)
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            raise ValueError(f"Invalid manifest format: {manifest_path}")

        files_items = list(data["files"].items())
        for dest_str, meta in files_items:
            if not isinstance(meta, dict):
                raise ValueError(f"Invalid manifest entry for {dest_str!r}")

        unique_keys: list[tuple[SingleProject, str]] = []
        seen_keys: set[tuple[SingleProject, str]] = set()
        for _dest_str, meta in files_items:
            source = str(meta.get("source") or "stac")
            if source in ("catalog_probe", "guessed") or source.startswith("cloud_zarr"):
                continue
            ds_id = _as_str(meta.get("dataset_id"))
            proj = _as_str(meta.get("project"))
            if proj in ("cmip7", "cmip6") and ds_id:
                ckey: tuple[SingleProject, str] = (proj, ds_id)  # type: ignore[assignment]
                if ckey not in seen_keys:
                    seen_keys.add(ckey)
                    unique_keys.append(ckey)

        sem = asyncio.Semaphore(8)

        solr_files: dict[str, dict[str, FileAsset]] = {}

        async def _check_one(
            proj: SingleProject, ds_id: str
        ) -> tuple[tuple[SingleProject, str], tuple[str, str | None, str | None, str | None]]:
            async with sem:
                status = await self._check_dataset_status(proj, ds_id)
                if proj == "cmip6" and status[0] in ("not_found", "error"):
                    latest, error = await self._solr_latest(ds_id)
                    if error:
                        status = ("error", None, None, error)
                    elif latest:
                        state = "current" if latest.id == ds_id else "superseded"
                        status = (state, latest.id, latest.version, "Latest version from Solr.")
                        if state == "current":
                            solr_files[ds_id] = {f.filename: f for f in latest.files}
                    elif status[0] == "not_found":
                        status = ("not_found", None, None, "No matching version confirmed.")
                return (proj, ds_id), status

        cache: dict[tuple[str, str], tuple[str, str | None, str | None, str | None]] = {}
        if unique_keys:
            checked = await asyncio.gather(*(_check_one(pr, di) for pr, di in unique_keys))
            for k, v in checked:
                cache[k] = v

        results: list[AuditFileResult] = []
        counts: Counter[str] = Counter()
        msg: str | None

        for dest_str, meta in files_items:
            fname = str(meta.get("filename") or Path(dest_str).name)
            source = str(meta.get("source") or "stac")
            ds_id = _as_str(meta.get("dataset_id"))
            proj = _as_str(meta.get("project"))

            if source in ("catalog_probe", "guessed"):
                st: Any = "unindexed"
                latest_id, latest_ver, msg = (
                    None,
                    None,
                    "Unindexed probe file; STAC retraction/version cannot be verified.",
                )
            elif source.startswith("cloud_zarr"):
                st = "cloud_mirror"
                latest_id, latest_ver, msg = (
                    None,
                    None,
                    "Third-party cloud Zarr mirror export; ESGF STAC audit not applicable.",
                )
            elif proj in ("cmip7", "cmip6") and ds_id:
                st, latest_id, latest_ver, msg = cache[(proj, ds_id)]
                if proj == "cmip6" and ds_id in solr_files:
                    asset = solr_files[ds_id].get(fname)
                    sha = _as_str(meta.get("sha256"))
                    if not asset:
                        st, msg = "error", "Solr did not confirm this file."
                    elif sha and (not asset.sha256 or asset.sha256.lower() != sha.lower()):
                        st, msg = "error", "Solr could not confirm the manifest SHA-256."
            else:
                st, latest_id, latest_ver, msg = (
                    "error",
                    None,
                    None,
                    "Missing project or dataset_id in manifest entry.",
                )

            counts[st] += 1
            results.append(
                AuditFileResult(
                    filename=fname,
                    dest_path=dest_str,
                    dataset_id=ds_id,
                    source=source,
                    status=st,
                    latest_dataset_id=latest_id,
                    latest_version=latest_ver,
                    message=msg,
                )
            )

        return AuditReport(
            manifest_path=str(manifest_path),
            total=len(results),
            current=counts["current"],
            retracted=counts["retracted"],
            superseded=counts["superseded"],
            unindexed=counts["unindexed"],
            cloud_mirror=counts["cloud_mirror"],
            errors=counts["error"] + counts["not_found"],
            results=results,
        )
