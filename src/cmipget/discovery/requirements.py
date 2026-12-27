"""CSV rows are independent selections, never a Cartesian product."""

from __future__ import annotations

import csv
from itertools import product
from pathlib import Path

import httpx

from cmipget.discovery.nodes import gather_bounded
from cmipget.discovery.semantics import file_overlaps_years
from cmipget.models import Query, SearchResult, parse_year_range

FIELDS = {
    "model": "source_id", "experiment": "experiment_id", "variable": "variable_id",
    "member": "variant_label", "variant": "variant_label", "grid": "grid_label",
    "frequency": "frequency", "years": "years", "project": "project",
    "table": "table_id", "table_id": "table_id", "branding": "branding_suffix",
    "branding_suffix": "branding_suffix", "region": "region", "realm": "realm",
}
REQUIRED, _VALID = {"source_id", "experiment_id", "variable_id", "frequency"}, set(FIELDS.values())

def read_requirements(path: str | Path) -> list[dict[str, str]]:
    rows = []
    try:
        with Path(path).expanduser().open(encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f, strict=True)
            fields = [FIELDS.get(k.strip(), k.strip()) for k in next(reader, [])]
            if not REQUIRED <= set(fields) <= _VALID or len(set(fields)) != len(fields):
                raise ValueError("Expected model,experiment,variable,frequency and optional fields")
            for line, vals in enumerate(reader, 2):
                if not vals:
                    continue
                if len(vals) != len(fields) or any(c in v for v in vals for c in ",\n\r"):
                    raise ValueError(f"Invalid requirements row {line}")
                row = {k: v.strip() for k, v in zip(fields, vals, strict=True) if v.strip()}
                if not REQUIRED <= row.keys():
                    raise ValueError(f"Missing required value on row {line}")
                Query.model_validate(row)
                rows.append(row)
    except csv.Error as exc:
        raise ValueError(str(exc)) from exc
    if not rows:
        raise ValueError("Empty requirements")
    return rows

def _matching_datasets(q: Query, result: SearchResult):
    hits, years = [], parse_year_range(q.years)
    match_keys = REQUIRED | {"grid_label", "variant_label", "table_id", "branding_suffix", "region"}
    for ds in result.datasets:
        if (q.project != "all" and ds.project != q.project) or any(
            getattr(q, k) and getattr(ds, k) not in getattr(q, k) for k in match_keys
        ):
            continue
        if q.realm and not (set(q.realm) & set(ds.realm)):
            continue
        files = [f for f in ds.files if file_overlaps_years(
            (f.start_year, f.end_year) if f.start_year is not None and f.end_year is not None
            else None, years,
        )]
        if files:
            hits.append(ds.model_copy(update={"files": files}))
    return hits

def _year_coverage(years, assets):
    first, last = years
    ivs = [(a.start_year, a.end_year) for a in assets
           if a.start_year is not None and a.end_year is not None]
    gaps, cur = [], first
    for s, e in sorted(ivs):
        if s > last:
            break
        if s > cur:
            gaps.append([cur, s - 1])
        cur = max(cur, e + 1)
    if cur <= last:
        gaps.append([cur, last])
    total = last - first + 1
    cov = total - sum(b - a + 1 for a, b in gaps)
    return dict(covered_years=cov, requested_years=total, year_coverage=cov / total,
                missing_year_ranges=gaps, unknown_year_files=len(assets) - len(ivs))

async def search_rows(query: Query, search):
    base, prepared = query.model_dump(exclude={"requirements"}), []
    for row in query.requirements:
        if (any("," in v or not v.strip() for v in row.values())
                or not REQUIRED <= row.keys() <= _VALID or not all(row.get(k) for k in REQUIRED)):
            raise ValueError("Invalid requirement fields")
        if any(getattr(query, k) for k in row if k != "project"):
            raise ValueError("Conflicting CSV and command-line filters")
        prepared.append((row, Query.model_validate({**base, **row})))

    async def _run(item: tuple[dict[str, str], Query]):
        row, q = item
        cell: dict = dict(request=row, status="error", files=0, bytes=0, members=[])
        notices: list[str] = []
        try:
            try:
                res = await search(q)
            except (httpx.HTTPError, RuntimeError, OSError):
                if q.project != "cmip6" or q.solr_search:
                    raise
                res = await search(q := q.model_copy(update={"solr_search": True}))
            hits = _matching_datasets(q, res)
            if (not hits and not q.solr_search and q.project != "cmip7"
                    and "solr" not in res.discovery_nodes):
                notices.extend(res.notices)
                res = await search(q.model_copy(update={"solr_search": True}))
                hits = _matching_datasets(q, res)
        except (httpx.HTTPError, RuntimeError, ValueError, OSError) as exc:
            return {**cell, "error": str(exc)}, [], [*notices, f"{row}: {exc}"], [], [], []
        notices.extend(res.notices)
        assets = {(d.id, f.filename): f for d in hits for f in d.files}
        ambig = any(
            len({v for d in hits if (v := getattr(d, a)) is not None}) > 1
            for a in ("variant_label", "grid_label", "branding_suffix", "table_id", "region")
        )
        status = (("error" if any("failed" in n.lower() for n in res.notices) else "zero")
                  if not assets else ("ambiguous" if ambig else "ok"))
        if years := parse_year_range(q.years):
            cell.update(_year_coverage(years, list(assets.values())))
            if status == "ok" and cell["missing_year_ranges"]:
                status = "unknown" if cell["unknown_year_files"] else "partial"
        cell.update(status=status, files=len(assets), project=q.project, frequency=q.frequency,
                    bytes=sum(f.size_bytes or 0 for f in assets.values()), datasets=len(hits),
                    members=sorted({d.variant_label for d in hits if d.variant_label}),
                    grids=sorted({d.grid_label for d in hits if d.grid_label}),
                    nodes=res.discovery_nodes)
        if status != "ok":
            notices.append(f"{row}: {status}")
        return cell, hits, notices, res.hints, res.warnings, res.discovery_nodes

    combined, coverage = SearchResult(query=query, total_matched=0, returned=0, datasets=[]), []
    for cell, hits, notices, hints, warnings, nodes in await gather_bounded(6, prepared, _run):
        coverage.append(cell)
        combined.datasets.extend(hits)
        combined.notices.extend(notices)
        combined.hints.extend(hints)
        combined.warnings.extend(warnings)
        combined.discovery_nodes.extend(n for n in nodes if n not in combined.discovery_nodes)
    combined.total_matched = combined.returned = len(combined.datasets)
    return combined, coverage

def matrix(query: Query, files):
    if not (query.source_id and query.experiment_id and query.variable_id):
        return []
    if len(query.source_id) * len(query.experiment_id) * len(query.variable_id) > 100000:
        return [dict(status="truncated", reason="Split query to inspect more than 100000 cells")]
    counts: dict[tuple, int] = {}
    for f in files:
        k = (f.source_id, f.experiment_id, f.variable_id)
        counts[k] = counts.get(k, 0) + 1
    return [dict(model=m, experiment=e, variable=v, files=counts.get((m, e, v), 0),
                 status="ok" if (m, e, v) in counts else "zero")
            for m, e, v in product(query.source_id, query.experiment_id, query.variable_id)]
