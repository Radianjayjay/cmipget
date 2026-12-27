from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from typing import Any
from urllib.parse import quote, urljoin

import httpx

from cmipget import models as m
from cmipget.core.security import is_safe_http_url, same_origin
from cmipget.discovery import parsing as P
from cmipget.discovery import semantics as S
from cmipget.discovery.audit import audit_manifest
from cmipget.discovery.cell_measures import fetch_cell_measures
from cmipget.discovery.facets import fetch_facets
from cmipget.discovery.nodes import NODES, _HttpClientOwner, gather_bounded, request_json
from cmipget.discovery.probe import probe_dataset_missing
from cmipget.discovery.solr import search_solr_datasets

_MAX_JSON_BYTES = 32 * 1024 * 1024


def _finalize_records(
    query: m.Query, records: list[m.DatasetRecord], notices: list[str]
) -> list[m.DatasetRecord]:
    if query.require_complete:
        records, cn = S.filter_complete_series(query, records)
        notices.extend(cn)
        if query.one_member:
            records = S.select_one_member(records, by_model_group=True)
        records, ln = S.limit_complete_groups(records, query.limit)
        notices.extend(ln)
        return records
    return (S.select_one_member(records) if query.one_member else records)[: query.limit]


class ESGFStacClient(_HttpClientOwner):
    """Async ESGF-NG STAC client with West/East discovery failover."""

    def __init__(
        self,
        *,
        node: m.NodeName = "auto",
        proxy: str | None = None,
        timeout: float = 20.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(proxy, timeout, http_client)
        self.node = node
        self.discovery_health: dict[str, dict[str, int]] = {}
        self._summaries_cache: dict[m.SingleProject, dict[str, list[str]]] = {}
        self._summaries_node: dict[m.SingleProject, str] = {}
        self._summaries_locks: dict[m.SingleProject, asyncio.Lock] = {}
        self._replicas: dict[str, tuple[float, m.DatasetRecord]] = {}
        self._replica_locks: dict[str, asyncio.Lock] = {}

    def _node_order(self, prefer_east: bool = False) -> list[str]:
        return (
            [self.node]
            if self.node in ("west", "east")
            else (["east", "west"] if prefer_east else ["west", "east"])
        )

    def _iter_nodes(self, project: m.SingleProject, prefer_east: bool = False):
        for n in self._node_order(prefer_east):
            base, cols = NODES[n]
            yield n, base, cols[project]

    async def _request_json(
        self, method: str, url: str, json_body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        stats = self.discovery_health.setdefault(
            "stac:" + str(httpx.URL(url).host), {"ok": 0, "failed": 0}
        )
        try:
            data = await request_json(
                self._get_client(), method, url, json_body=json_body, max_bytes=_MAX_JSON_BYTES
            )
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object from {url}, got {type(data).__name__}")
        except Exception:
            stats["failed"] += 1
            raise
        stats["ok"] += 1
        return data

    async def get_summaries(self, project: m.SingleProject) -> dict[str, list[str]]:
        if project in self._summaries_cache:
            return self._summaries_cache[project]
        async with self._summaries_locks.setdefault(project, asyncio.Lock()):
            if project in self._summaries_cache:
                return self._summaries_cache[project]
            last_err, pfx = None, f"{project}:"
            for node, base, col in self._iter_nodes(project):
                try:
                    data = await self._request_json("GET", f"{base}/collections/{col}")
                    out = {
                        (k[len(pfx) :] if k.startswith(pfx) else k): [str(i) for i in v if i != ""]
                        for k, v in (data.get("summaries") or {}).items()
                        if isinstance(v, list)
                    }
                    self._summaries_cache[project], self._summaries_node[project] = out, node
                    return out
                except Exception as exc:
                    last_err = exc
            raise RuntimeError(f"Failed STAC summaries for {project}: {last_err}") from last_err

    async def facets(
        self,
        project: m.SingleProject,
        fields: list[str] | None = None,
        query: m.Query | None = None,
    ) -> m.FacetResult:
        return await fetch_facets(self, project, fields, query)

    async def _fetch_raw_features(
        self,
        project: m.SingleProject,
        query: m.Query,
        max_items: int,
        fields_include: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int, str]:
        cql, last_err, empty_node = P.build_cql2_filter(query, project), None, None
        max_pages = max(20, (max_items // 10) + 10)
        for node, base, col in self._iter_nodes(project):
            body: dict[str, Any] = {"collections": [col], "limit": min(100, max_items)}
            if cql:
                body["filter-lang"], body["filter"] = "cql2-json", cql
            if fields_include is not None:
                body["fields"] = {"include": fields_include, "exclude": ["assets", "geometry"]}
            try:
                features, server_m, cur_body, seen_r, pages = [], None, body, set(), 0
                next_req: tuple[str, str, dict[str, Any] | None] | None = (
                    "POST",
                    f"{base}/search",
                    body,
                )
                while next_req and len(features) < max_items and pages < max_pages:
                    method, url, payload = next_req
                    rkey = (method, url, json.dumps(payload, sort_keys=True) if payload else "")
                    if rkey in seen_r:
                        break
                    seen_r.add(rkey)
                    pages += 1
                    page = await self._request_json(method, url, payload)
                    if server_m is None:
                        ctx, raw_m = page.get("context"), page.get("numberMatched")
                        if raw_m is None and isinstance(ctx, dict):
                            raw_m = ctx.get("matched")
                        server_m = P._valid_nonneg_int(raw_m)
                    if not isinstance(batch := page.get("features"), list):
                        raise ValueError("Invalid STAC features")
                    vbatch = [b for b in batch if isinstance(b, dict)]
                    features.extend(vbatch)
                    if not vbatch or len(features) >= max_items:
                        break
                    nxt = next(
                        (
                            ln
                            for ln in (page.get("links") or [])
                            if isinstance(ln, dict) and ln.get("rel") == "next"
                        ),
                        None,
                    )
                    if not nxt or not nxt.get("href"):
                        break
                    lm = str(nxt.get("method", "GET")).upper()
                    if lm not in ("GET", "POST"):
                        raise RuntimeError(f"Unsupported STAC pagination HTTP method: {lm}")
                    lh = urljoin(url, str(nxt["href"]))
                    if not is_safe_http_url(lh) or not same_origin(lh, base):
                        raise RuntimeError(f"Refusing cross-origin STAC pagination link: {lh}")
                    if lm == "POST":
                        lb = nxt.get("body") or {}
                        cur_body = {**cur_body, **lb} if nxt.get("merge") else lb
                        next_req = (lm, lh, cur_body)
                    else:
                        next_req = (lm, lh, None)
                matched = server_m if server_m is not None else len(features)
                if not features and not matched:
                    empty_node = node
                    continue
                return features[:max_items], matched, node
            except Exception as exc:
                last_err = exc
        if empty_node:
            return [], 0, empty_node
        raise RuntimeError(
            f"STAC search failed on all nodes for {project}: {last_err}"
        ) from last_err

    async def _probe_records(self, records: list[m.DatasetRecord], notices: list[str]):
        client = self._get_client()
        return await gather_bounded(4, records, lambda r: probe_dataset_missing(r, client, notices))

    async def _fetch_cell_measures(
        self, project: m.SingleProject, datasets: list[m.DatasetRecord]
    ) -> tuple[list[m.DatasetRecord], list[str]]:
        return await fetch_cell_measures(self._fetch_raw_features, project, datasets)

    async def _fetch_complete_candidates(
        self, project: m.SingleProject, query: m.Query, raw_limit: int
    ) -> tuple[list[dict[str, Any]], int, str, list[str]]:
        exps, vars_ = sorted(set(query.experiment_id)), sorted(set(query.variable_id))
        combos = (
            [([e], [v]) for e in exps for v in vars_]
            if exps and vars_
            else [([e], []) for e in exps]
            if len(exps) > 1
            else [([], [v]) for v in vars_]
            if len(vars_) > 1
            else []
        )
        if len(combos) <= 1 or len(combos) > 12:
            notices = (
                [
                    f"--complete query spans {len(combos)} (experiment, variable) pairs (>12); "
                    "skipped bucket partitioning."
                ]
                if len(combos) > 12
                else []
            )
            feats, matched, node = await self._fetch_raw_features(
                project, query, max_items=raw_limit
            )
            return feats, matched, node, notices
        per_b = min(
            2000, max(query.limit * 10, 250) if query.one_member else max(query.limit * 4, 200)
        )
        bres = await gather_bounded(
            4,
            combos,
            lambda pair: self._fetch_raw_features(
                project,
                query.model_copy(update={"experiment_id": pair[0], "variable_id": pair[1]}),
                max_items=per_b,
            ),
        )
        merged, seen_ids, total_m, node = [], set(), 0, self._node_order()[0]
        for feats, bm, bn in bres:
            node, total_m = bn, total_m + bm
            for feat in feats:
                fid = str(feat.get("id") or "")
                if not fid or fid not in seen_ids:
                    if fid:
                        seen_ids.add(fid)
                    merged.append(feat)
        return merged, total_m, node, []

    async def _search_single(
        self, project: m.SingleProject, query: m.Query
    ) -> tuple[list[m.DatasetRecord], list[m.DatasetRecord], int, str | None, list[str]]:
        if (project == "cmip7" and query.table_id) or (
            project == "cmip6" and (query.branding_suffix or query.region)
        ):
            return [], [], 0, None, []
        raw_lim = (
            min(5000, max(query.limit * 4, 100))
            if (query.one_member or query.require_complete or query.years)
            else query.limit
        )
        notices = (
            ["--solr-search applies to CMIP6 only; ignored for CMIP7."]
            if project == "cmip7" and query.solr_search and query.project == "cmip7"
            else []
        )
        features, fails = [], sum(s["failed"] for s in self.discovery_health.values())
        targeted = bool(query.source_id and query.variable_id)
        total_m, node_name, stac_exc = 0, None, None
        try:
            if query.require_complete:
                features, total_m, node_name, cn = await self._fetch_complete_candidates(
                    project, query, raw_lim
                )
                notices.extend(cn)
            else:
                features, total_m, node_name = await self._fetch_raw_features(
                    project, query, max_items=raw_lim
                )
        except Exception as exc:
            if project != "cmip6" or not (query.solr_search or targeted):
                raise
            stac_exc = exc
            notices.append(f"STAC search failed ({exc}); falling back to CMIP6 Solr discovery.")
        if not features and sum(s["failed"] for s in self.discovery_health.values()) > fails:
            notices.append("Some discovery requests failed. Empty results are inconclusive.")
        node_fb = node_name or self._node_order()[0]
        records = [P.parse_stac_feature(f, project, node_fb) for f in features]
        if project == "cmip6" and (query.solr_search or (targeted and not records)):
            srecs, snotes = await search_solr_datasets(
                query,
                proxy=self.proxy,
                timeout=max(self.timeout, 15.0),
                max_files=max(raw_lim * 10, 2000),
                health=self.discovery_health,
                http_client=self._get_client(),
            )
            notices.extend(snotes)
            if srecs:
                records, added, mrep = P._merge_dataset_records(records, srecs)
                total_m = len(records) if stac_exc else max(total_m + added, len(records))
                notices.append(
                    f"CMIP6 Solr joint discovery added {added} dataset(s) and "
                    f"merged {mrep} replica(s)."
                )
                node_name = node_name or "solr"
            elif stac_exc is not None:
                raise stac_exc
            else:
                notices.append("CMIP6 Solr joint discovery returned no usable datasets.")
        yr = m.parse_year_range(query.years)
        if yr is None:
            records = _finalize_records(query, records, notices)
            if query.probe_missing and records:
                records = [r[0] for r in await self._probe_records(records, notices)]
        else:
            if query.probe_missing and records:
                mp = max(query.limit * 2, 40)
                if len(records) > mp:
                    notices.append(f"Capped --probe-missing to {mp} of {len(records)} candidates.")
                    head = [r[0] for r in await self._probe_records(records[:mp], notices)]
                    records = [*head, *records[mp:]]
                else:
                    records = [r[0] for r in await self._probe_records(records, notices)]
            filtered = P._apply_years_filter(records, yr)
            if (
                not query.require_complete
                and len(filtered) < query.limit
                and total_m > len(features)
                and raw_lim < min(total_m, 2000)
            ):
                wider_lim = min(total_m, 2000)
                try:
                    w_feats, w_tot, w_node = await self._fetch_raw_features(
                        project, query, max_items=wider_lim
                    )
                except Exception:
                    w_feats = []
                if len(w_feats) > len(features):
                    prev_ids = {f.get("id") for f in features if f.get("id")}
                    features = w_feats
                    total_m = max(total_m, w_tot)
                    node_name = w_node or node_name
                    use_node = node_name or node_fb
                    extra_recs = [
                        P.parse_stac_feature(f, project, use_node)
                        for f in w_feats
                        if not f.get("id") or f.get("id") not in prev_ids
                    ]
                    if extra_recs:
                        records, _, _ = P._merge_dataset_records(records, extra_recs)
                    filtered = P._apply_years_filter(records, yr)
            if (
                project == "cmip6"
                and targeted
                and not filtered
                and not query.solr_search
                and node_name != "solr"
            ):
                srecs, snotes = await search_solr_datasets(
                    query,
                    proxy=self.proxy,
                    timeout=max(self.timeout, 15.0),
                    max_files=max(raw_lim * 10, 2000),
                    health=self.discovery_health,
                    http_client=self._get_client(),
                )
                notices.extend(snotes)
                if srecs:
                    records, added, mrep = P._merge_dataset_records(records, srecs)
                    total_m = max(total_m + added, len(records))
                    notices.append(
                        f"CMIP6 Solr joint discovery added {added} dataset(s) and "
                        f"merged {mrep} replica(s)."
                    )
                    node_name = node_name or "solr"
                    filtered = P._apply_years_filter(records, yr)
            if total_m > len(features) and len(filtered) < query.limit:
                notices.append(
                    f"Year filter scanned {len(features)} of {total_m} matched datasets; "
                    "narrow your query or raise --limit if expected years were missed."
                )
            records = _finalize_records(query, filtered, notices)
        ancillary: list[m.DatasetRecord] = []
        if query.with_cell_measures and records:
            ancillary, anc_n = await self._fetch_cell_measures(project, records)
            notices.extend(anc_n)
        return records, ancillary, total_m, node_name, notices

    async def search(self, query: m.Query) -> m.SearchResult:
        targets: list[m.SingleProject] = (
            ["cmip7", "cmip6"] if query.project == "all" else [query.project]
        )

        async def _run_proj(proj: m.SingleProject):
            prim, anc, matched, node, p_notes = await self._search_single(proj, query)
            cross = (proj == "cmip7" and bool(query.table_id)) or (
                proj == "cmip6" and bool(query.branding_suffix or query.region)
            )
            p_hints = []
            if matched == 0 or cross:
                sums = None
                if S.needs_semantic_summaries(query):
                    try:
                        sums = await self.get_summaries(proj)
                    except Exception:
                        pass
                p_hints = S.collect_semantic_hints(query, proj, sums)
            return proj, prim, anc, matched, node, p_notes, p_hints

        proj_res = (
            list(await asyncio.gather(*(_run_proj(p) for p in targets)))
            if len(targets) > 1
            else [await _run_proj(targets[0])]
        )
        prim_all, anc_all, total_m, nodes_used, hints, notices = [], [], 0, [], [], []
        for proj, prim, anc, matched, node, p_notes, p_hints in proj_res:
            prim_all.extend(prim)
            anc_all.extend(anc)
            total_m += matched
            notices.extend(p_notes)
            hints.extend(p_hints)
            if node and node not in nodes_used:
                nodes_used.append(node)
            if (
                proj == "cmip6"
                and "solr" not in nodes_used
                and any("CMIP6 Solr joint discovery" in n for n in p_notes)
            ):
                nodes_used.append("solr")
        if query.project == "all" and len(prim_all) > query.limit:
            if query.require_complete:
                prim_all, ln = S.limit_complete_groups(prim_all, query.limit)
                notices.extend(ln)
            else:
                buckets = [p[1] for p in proj_res if p[1]]
                interleaved: list[m.DatasetRecord] = []
                idx = 0
                while len(interleaved) < query.limit:
                    added_any = False
                    for b in buckets:
                        if idx < len(b):
                            interleaved.append(b[idx])
                            added_any = True
                            if len(interleaved) >= query.limit:
                                break
                    if not added_any:
                        break
                    idx += 1
                prim_all = interleaved
            kept = {(d.project, d.source_id, d.grid_label) for d in prim_all}
            anc_all = [a for a in anc_all if (a.project, a.source_id, a.grid_label) in kept]
        all_ds = [*prim_all, *anc_all]
        probe_counts = Counter(f.source for r in all_ds for f in r.files)
        for src, lbl in (
            ("catalog_probe", "THREDDS catalog.xml"),
            ("guessed", "time-gap guessing"),
        ):
            if cnt := probe_counts[src]:
                notices.append(
                    f"Probed {cnt} unindexed file(s) via {lbl} "
                    f"(source='{src}', sha256=null, not verified against STAC)."
                )
        return m.SearchResult(
            query=query,
            total_matched=total_m,
            returned=len(all_ds),
            datasets=all_ds,
            warnings=S.analyze_ambiguities(query, prim_all),
            hints=hints,
            notices=notices,
            discovery_nodes=nodes_used,
        )

    async def lookup_replica_urls(
        self,
        project: m.SingleProject,
        item_id: str,
        filename: str,
        exclude_urls: set[str] | None = None,
        *,
        pid: str | None = None,
        expected_sha256: str | None = None,
        expected_size: int | None = None,
        require_confirmed: bool = False,
    ) -> list[str]:
        """Look up alternate download URLs across West/East STAC nodes (and PID fallback)."""
        excl = set(exclude_urls or ())
        confirmed: list[str] = []
        unconfirmed: list[str] = []
        seen_c, seen_u = set(excl), set(excl)

        def _collect(recs: list[m.DatasetRecord]) -> None:
            for rec in recs:
                for f in rec.files:
                    if f.filename != filename:
                        continue
                    if (
                        expected_size is not None
                        and f.size_bytes is not None
                        and expected_size != f.size_bytes
                    ):
                        continue
                    if (
                        expected_sha256 is not None
                        and f.sha256 is not None
                        and expected_sha256.lower() != f.sha256.lower()
                    ):
                        continue
                    has_exp = expected_size is not None or expected_sha256 is not None
                    sz_ok = expected_size is None or (
                        f.size_bytes is not None and f.size_bytes == expected_size
                    )
                    sha_ok = expected_sha256 is None or (
                        f.sha256 is not None and f.sha256.lower() == expected_sha256.lower()
                    )
                    bucket, seen = (
                        (confirmed, seen_c)
                        if (has_exp and sz_ok and sha_ok)
                        else (unconfirmed, seen_u)
                    )
                    for u in (f.href, *f.alternate_urls):
                        if u not in seen:
                            seen.add(u)
                            bucket.append(u)

        if P._is_valid_stac_item_id(item_id):
            enc = quote(item_id, safe="")
            for node, base, col in self._iter_nodes(project):
                url = f"{base}/collections/{col}/items/{enc}"
                try:
                    async with self._replica_locks.setdefault(url, asyncio.Lock()):
                        cached = self._replicas.get(url)
                        if cached and cached[0] > time.monotonic():
                            rec = cached[1]
                        else:
                            feat = await self._request_json("GET", url)
                            props = feat.get("properties")
                            if isinstance(props, dict) and props.get("retracted") is True:
                                continue
                            rec = P.parse_stac_feature(feat, project, node)
                            if len(self._replicas) >= 64:
                                old_u = next(iter(self._replicas))
                                self._replicas.pop(old_u, None)
                                lk = self._replica_locks.get(old_u)
                                if lk is not None and not lk.locked():
                                    self._replica_locks.pop(old_u, None)
                            self._replicas[url] = (time.monotonic() + 60, rec)
                except Exception:
                    continue
                _collect([rec])
        if not confirmed and pid:
            for node, base, col in self._iter_nodes(project):
                body = {
                    "collections": [col],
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
                    page = await self._request_json("POST", f"{base}/search", body)
                    if isinstance(feats := page.get("features") or [], list):
                        _collect(
                            [
                                P.parse_stac_feature(f, project, node)
                                for f in feats
                                if isinstance(f, dict)
                            ]
                        )
                except Exception:
                    continue
        if require_confirmed:
            return confirmed
        return [*confirmed, *(u for u in unconfirmed if u not in seen_c)]

    async def audit_manifest(self, target: str | Any) -> m.AuditReport:
        return await audit_manifest(self, target)
