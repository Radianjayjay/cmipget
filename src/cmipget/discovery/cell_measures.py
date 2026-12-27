from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from cmipget import models as m
from cmipget.discovery import parsing as P
from cmipget.discovery.nodes import gather_bounded

_FeaturePage = tuple[list[dict[str, Any]], int, str]
_FetchFeatures = Callable[[m.SingleProject, m.Query, int], Awaitable[_FeaturePage]]
_Job = tuple[str, str | None, list[str], str | None, str, str | None]


async def fetch_cell_measures(
    fetch_features: _FetchFeatures,
    project: m.SingleProject,
    datasets: list[m.DatasetRecord],
) -> tuple[list[m.DatasetRecord], list[str]]:
    """Fetch both ancillary variables for each distinct model/grid/domain in one search."""
    existing = {d.id for d in datasets}
    needed: dict[tuple[str, str | None, str], tuple[list[str], str | None, str, str | None]] = {}
    for ds in datasets:
        if not ds.source_id or ds.variable_id in {"areacello", "areacella", "sftof", "sftlf"}:
            continue
        realms = set(ds.realm)
        if realms & P._OCEAN_REALMS or (ds.table_id or "").startswith("O"):
            domain, variables, table = "ocean", ["areacello", "sftof"], "Ofx"
        elif realms & P._ATMOS_REALMS or (ds.table_id or "").startswith(("A", "L", "E")):
            domain, variables, table = "atmos", ["areacella", "sftlf"], "fx"
        else:
            continue
        needed.setdefault(
            (ds.source_id, ds.grid_label, domain),
            (variables, ds.experiment_id, table, ds.region),
        )
    if not needed:
        return [], []

    jobs: list[_Job] = [
        (source, grid, variables, preferred_experiment, table, region)
        for (source, grid, _), (variables, preferred_experiment, table, region) in needed.items()
    ]

    async def _query_one(job: _Job) -> tuple[list[m.DatasetRecord], list[str]]:
        source, grid, variables, preferred_experiment, table, region = job
        kw: dict[str, Any] = {
            "project": project,
            "source_id": [source],
            "grid_label": [grid] if grid else [],
        }
        if project == "cmip7":
            kw["frequency"] = ["fx"]
            if region:
                kw["region"] = [region]
        else:
            kw["table_id"] = [table]

        async def search(names: list[str]) -> tuple[list[m.DatasetRecord], bool]:
            limit = 8 * len(names)
            query = m.Query(**kw, variable_id=names, limit=limit)
            feats, matched, node = await fetch_features(project, query, limit)
            records = [P.parse_stac_feature(feature, project, node) for feature in feats]
            return records, matched > len(feats) or len(feats) == limit

        try:
            parsed, truncated = await search(variables)
            if not parsed and not truncated:
                return [], []
        except Exception as exc:
            cause = exc.__cause__ or exc
            if isinstance(cause, httpx.HTTPStatusError):
                status = cause.response.status_code
                if status == 429 or status >= 500:
                    return [], [f"{source}:{variable}" for variable in variables]
            parsed, truncated = [], False

        selected, failures = [], []
        for variable in variables:
            candidates = [record for record in parsed if record.variable_id == variable]
            # A combined search stops at the first nonempty node. Its page may
            # also be dominated by one variable. Restore the per-variable budget.
            if not candidates or (truncated and len(candidates) < 8):
                try:
                    individual, _ = await search([variable])
                    candidates.extend(r for r in individual if r.variable_id == variable)
                except Exception:
                    failures.append(f"{source}:{variable}")
            usable = [r for r in candidates if r.files and r.id not in existing]
            if usable:
                selected.append(
                    next((r for r in usable if r.experiment_id == preferred_experiment), usable[0])
                )
        return selected, failures

    extra, seen_variables, failed = [], set(), []
    for selected, failures in await gather_bounded(4, jobs, _query_one):
        failed.extend(failures)
        for record in selected:
            if record.id not in existing:
                existing.add(record.id)
                extra.append(record)
                if record.variable_id:
                    seen_variables.add(record.variable_id)
    notices = []
    if extra:
        notices.append(
            f"Attached {len(extra)} cell-measure/ancillary dataset(s): "
            f"{', '.join(sorted(seen_variables))} (--with-cell-measures)."
        )
    if failed:
        notices.append(f"Some cell-measure lookups failed ({', '.join(failed[:4])}).")
    return extra, notices
