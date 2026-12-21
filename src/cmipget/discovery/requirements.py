"""CSV rows are independent selections, never a Cartesian product."""

from __future__ import annotations

import csv
from itertools import product
from pathlib import Path

import httpx

from cmipget.discovery.semantics import file_overlaps_years
from cmipget.models import Query, SearchResult, parse_year_range

FIELDS = {
    "model": "source_id",
    "experiment": "experiment_id",
    "variable": "variable_id",
    "member": "variant_label",
    "variant": "variant_label",
    "grid": "grid_label",
    "frequency": "frequency",
    "years": "years",
    "project": "project",
}
REQUIRED = {"source_id", "experiment_id", "variable_id", "frequency"}


def read_requirements(path: str | Path) -> list[dict[str, str]]:
    rows = []
    try:
        with Path(path).expanduser().open(encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f, strict=True)
            fields = [FIELDS.get(k.strip(), k.strip()) for k in next(reader, [])]
            if not REQUIRED <= set(fields) <= set(FIELDS.values()) or len(set(fields)) != len(
                fields
            ):
                raise ValueError(
                    "Expected model,experiment,variable,frequency and optional "
                    "project,member,grid,years"
                )
            for line, values in enumerate(reader, 2):
                if not values:
                    continue
                if len(values) != len(fields) or any(
                    "," in v or "\n" in v or "\r" in v for v in values
                ):
                    raise ValueError(f"Invalid requirements row {line}")
                row = {k: v.strip() for k, v in zip(fields, values, strict=True) if v.strip()}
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
    hits = []
    years = parse_year_range(q.years)
    for ds in result.datasets:
        if q.project != "all" and ds.project != q.project:
            continue
        if any(
            getattr(q, k) and getattr(ds, k) not in getattr(q, k)
            for k in REQUIRED | {"grid_label", "variant_label"}
        ):
            continue
        files = [
            f
            for f in ds.files
            if file_overlaps_years(
                (f.start_year, f.end_year) if f.start_year and f.end_year else None,
                years,
            )
        ]
        if files:
            hits.append(ds.model_copy(update={"files": files}))
    return hits


def _year_coverage(years, assets):
    """Merge inclusive spans without counting overlapping files twice."""
    first, last = years
    intervals = []
    unknown = 0
    for asset in assets:
        if asset.start_year is None or asset.end_year is None:
            unknown += 1
        else:
            intervals.append((asset.start_year, asset.end_year))
    gaps = []
    cursor = first
    for start, end in sorted(intervals):
        if start > last:
            break
        if start > cursor:
            gaps.append([cursor, start - 1])
        cursor = max(cursor, end + 1)
    if cursor <= last:
        gaps.append([cursor, last])
    total = last - first + 1
    covered = total - sum(b - a + 1 for a, b in gaps)
    return dict(
        covered_years=covered,
        requested_years=total,
        year_coverage=covered / total,
        missing_year_ranges=gaps,
        unknown_year_files=unknown,
    )


async def search_rows(query: Query, search):
    combined = SearchResult(query=query, total_matched=0, returned=0, datasets=[])
    coverage = []
    for row in query.requirements:
        if any("," in v or not v.strip() for v in row.values()):
            raise ValueError("Use one non-empty value per requirement field")
        if not REQUIRED <= row.keys() <= set(FIELDS.values()) or not all(
            row.get(k) for k in REQUIRED
        ):
            raise ValueError("Invalid requirement fields")
        if any(getattr(query, k) for k in row if k != "project"):
            raise ValueError("Conflicting CSV and command-line filters")
        q = Query.model_validate({**query.model_dump(exclude={"requirements"}), **row})
        cell: dict = dict(request=row, status="error", files=0, bytes=0, members=[])
        coverage.append(cell)
        try:
            try:
                result = await search(q)
            except (httpx.HTTPError, RuntimeError, OSError):
                if q.project != "cmip6" or q.solr_search:
                    raise
                q = q.model_copy(update={"solr_search": True})
                result = await search(q)
            hits = _matching_datasets(q, result)
            if (
                not hits
                and not q.solr_search
                and q.project != "cmip7"
                and "solr" not in result.discovery_nodes
            ):
                combined.notices.extend(result.notices)
                result = await search(q.model_copy(update={"solr_search": True}))
                hits = _matching_datasets(q, result)
        except (httpx.HTTPError, RuntimeError, ValueError, OSError) as exc:
            cell["error"] = str(exc)
            combined.notices.append(f"{row}: {exc}")
            continue
        combined.notices.extend(result.notices)
        combined.hints.extend(result.hints)
        combined.warnings.extend(result.warnings)
        assets = {(d.id, f.filename): f for d in hits for f in d.files}
        members = sorted({d.variant_label for d in hits if d.variant_label})
        status = "ok"
        if not assets:
            status = "error" if any("failed" in n.lower() for n in result.notices) else "zero"
        elif (
            len({d.variant_label for d in hits}) > 1
            or len({d.grid_label for d in hits}) > 1
            or len({d.branding_suffix for d in hits}) > 1
        ):
            status = "ambiguous"
        if years := parse_year_range(q.years):
            cell.update(_year_coverage(years, assets.values()))
            if status == "ok" and cell["missing_year_ranges"]:
                status = "unknown" if cell["unknown_year_files"] else "partial"
        cell.update(
            status=status,
            files=len(assets),
            bytes=sum(f.size_bytes or 0 for f in assets.values()),
            members=members,
            grids=sorted({d.grid_label for d in hits if d.grid_label}),
            project=q.project,
            frequency=q.frequency,
            datasets=len(hits),
            nodes=result.discovery_nodes,
        )
        if status != "ok":
            combined.notices.append(f"{row}: {status}")
        combined.datasets.extend(hits)
        for node in result.discovery_nodes:
            if node not in combined.discovery_nodes:
                combined.discovery_nodes.append(node)
    combined.total_matched = combined.returned = len(combined.datasets)
    return combined, coverage


def matrix(query: Query, files):
    if not (query.source_id and query.experiment_id and query.variable_id):
        return []
    if len(query.source_id) * len(query.experiment_id) * len(query.variable_id) > 100000:
        return [dict(status="truncated", reason="Split query to inspect more than 100000 cells")]
    counts: dict[tuple, int] = {}
    for f in files:
        key = (f.source_id, f.experiment_id, f.variable_id)
        counts[key] = counts.get(key, 0) + 1
    return [
        dict(
            model=m,
            experiment=e,
            variable=v,
            files=counts.get((m, e, v), 0),
            status="ok" if (m, e, v) in counts else "zero",
        )
        for m, e, v in product(query.source_id, query.experiment_id, query.variable_id)
    ]
