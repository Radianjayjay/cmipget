"""CMIP7 release support: catalog cache, diffs, CV sync, subscriptions, and offline query."""

from __future__ import annotations

import builtins
import hashlib
import json
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from cmipget import models as m
from cmipget.core.filesystem import default_cache_dir, file_lock
from cmipget.core.security import is_safe_http_url
from cmipget.core.storage import _atomic_write_json
from cmipget.discovery.nodes import make_client, request_json
from cmipget.discovery.parsing import _parse_dt_year
from cmipget.discovery.semantics import select_one_member

DEFAULT_CATALOG_TTL = 6 * 3600  # D02: 6 hours
DEFAULT_CV_URLS: dict[m.SingleProject, dict[str, str]] = {
    "cmip7": {
        "source_id": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP7-CVs/main/CMIP7_source_id.json",
        "experiment_id": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP7-CVs/main/CMIP7_experiment_id.json",
        "institution_id": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP7-CVs/main/CMIP7_institution_id.json",
        "frequency": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP7-CVs/main/CMIP7_frequency.json",
        "realm": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP7-CVs/main/CMIP7_realm.json",
    },
    "cmip6": {
        "source_id": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP6_CVs/main/CMIP6_source_id.json",
        "experiment_id": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP6_CVs/main/CMIP6_experiment_id.json",
        "institution_id": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP6_CVs/main/CMIP6_institution_id.json",
        "frequency": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP6_CVs/main/CMIP6_frequency.json",
        "realm": "https://raw.githubusercontent.com/WCRP-CMIP/CMIP6_CVs/main/CMIP6_realm.json",
    },
}
_DIFF_FIELDS = ("institution_id", "source_id", "experiment_id", "variable_id", "version")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _catalog_dir(cache_dir: Path | None = None) -> Path:
    return (Path(cache_dir).expanduser() if cache_dir else default_cache_dir()) / "catalog"


def _query_key(project: str, node: str, query: m.Query) -> str:
    payload = {
        "project": project,
        "node": node,
        **{
            k: sorted(getattr(query, k))
            for k in (
                "source_id",
                "experiment_id",
                "variable_id",
                "table_id",
                "frequency",
                "realm",
                "variant_label",
                "grid_label",
                "activity_id",
                "institution_id",
                "branding_suffix",
                "region",
            )
            if getattr(query, k)
        },
        "years": query.years,
        "latest": query.latest,
        "one_member": query.one_member,
        "limit": query.limit,
        "retracted": query.retracted,
        "probe_missing": query.probe_missing,
        "require_complete": query.require_complete,
        "with_cell_measures": query.with_cell_measures,
        "solr_search": query.solr_search,
        "requirements": query.requirements,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()[:20]


def _dataset_summary(ds: m.DatasetRecord) -> dict[str, Any]:
    return {
        "id": ds.id,
        "project": ds.project,
        "institution_id": ds.institution_id,
        "source_id": ds.source_id,
        "experiment_id": ds.experiment_id,
        "variable_id": ds.variable_id,
        "table_id": ds.table_id,
        "frequency": ds.frequency,
        "realm": ds.realm,
        "variant_label": ds.variant_label,
        "grid_label": ds.grid_label,
        "activity_id": ds.activity_id,
        "branding_suffix": ds.branding_suffix,
        "region": ds.region,
        "start_datetime": ds.start_datetime,
        "end_datetime": ds.end_datetime,
        "version": ds.version,
        "file_count": len(ds.files),
        "total_size_bytes": ds.total_size_bytes,
    }


def _snapshot_from_search(
    res: m.SearchResult, *, node: str, source: str = "stac", complete: bool | None = None
) -> dict[str, Any]:
    if complete is None:
        q = res.query
        client_filtered = bool(q.one_member or q.years or q.require_complete)
        no_err = not any(
            "failed" in n.lower() or "sampled" in n.lower() or "aligned --limit" in n.lower()
            for n in res.notices
        )
        raw_cap = min(5000, max(q.limit * 4, 100)) if client_filtered else q.limit
        complete = no_err and (
            res.total_matched <= raw_cap
            if client_filtered
            else (res.returned >= res.total_matched and not q.with_cell_measures)
        )
    return {
        "version": 1,
        "project": res.query.project,
        "node": node,
        "source": source,
        "fetched_at": _now_iso(),
        "fetched_ts": time.time(),
        "complete": bool(complete),
        "total_matched": res.total_matched,
        "returned": res.returned,
        "query": res.query.model_dump(mode="json"),
        "datasets": [_dataset_summary(d) for d in res.datasets],
    }


class CatalogCache:
    """D01/D02/D07: Isolated local catalog metadata cache with 6h TTL and stale fallback."""

    def __init__(self, cache_dir: Path | None = None, ttl_seconds: int = DEFAULT_CATALOG_TTL):
        self.root = _catalog_dir(cache_dir)
        self.ttl_seconds = ttl_seconds

    def _path(self, project: str, node: str, query: m.Query) -> Path:
        return self.root / f"snap_{project}_{node}_{_query_key(project, node, query)}.json"

    def load(self, project: str, node: str, query: m.Query) -> dict[str, Any] | None:
        path = self._path(project, node, query)
        if not path.is_file() or path.is_symlink():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        age = max(0.0, time.time() - float(data.get("fetched_ts") or 0.0))
        return {
            **data,
            "cached": True,
            "stale": age > self.ttl_seconds,
            "age_seconds": round(age, 1),
        }

    def save(self, project: str, node: str, query: m.Query, snapshot: dict[str, Any]) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(project, node, query)
        with file_lock(self.root / ".catalog.lock"):
            _atomic_write_json(path, json.dumps(snapshot, indent=2, sort_keys=True))
        return path

    async def get_or_fetch(
        self,
        query: m.Query,
        fetcher,
        *,
        node: str = "auto",
        refresh: bool = False,
        source: str = "stac",
    ) -> dict[str, Any]:
        """D01/D02: Reuse fresh cache, refresh when expired, keep stale snapshot on failure."""
        cached = self.load(query.project, node, query)
        if cached and not refresh and not cached["stale"]:
            return cached
        try:
            res = await fetcher(query)
            snap = _snapshot_from_search(res, node=node, source=source)
            self.save(query.project, node, query, snap)
            return {**snap, "cached": False, "stale": False, "previous": cached}
        except Exception as exc:
            if cached is not None:
                return {**cached, "stale": True, "refresh_error": f"{type(exc).__name__}: {exc}"}
            raise


def diff_snapshots(prev: dict[str, Any], curr: dict[str, Any]) -> dict[str, Any]:
    """D03: Compare two complete snapshots for new releases without false disappearances."""
    warnings: list[str] = []
    if prev.get("project") != curr.get("project") or prev.get("query") != curr.get("query"):
        return {
            "comparable": False,
            "warnings": ["Snapshots use different project or filter criteria."],
            "added": {},
            "added_dataset_ids": [],
            "removed_dataset_ids": [],
        }
    prev_ok, curr_ok = bool(prev.get("complete")), bool(curr.get("complete"))
    if not prev_ok or not curr_ok:
        warnings.append(
            "Incomplete or sampled snapshot detected; missing entries are not reported as removed."
        )
    p_ds, c_ds = prev.get("datasets") or [], curr.get("datasets") or []
    added: dict[str, list[str]] = {}
    for field in _DIFF_FIELDS:
        p_vals = {d[field] for d in p_ds if d.get(field)}
        c_vals = {d[field] for d in c_ds if d.get(field)}
        if diff := sorted(c_vals - p_vals):
            added[field] = diff
    p_ids = {d["id"] for d in p_ds if d.get("id")}
    c_ids = {d["id"] for d in c_ds if d.get("id")}
    return {
        "comparable": prev_ok and curr_ok,
        "prev_fetched_at": prev.get("fetched_at"),
        "curr_fetched_at": curr.get("fetched_at"),
        "added": added,
        "added_dataset_ids": sorted(c_ids - p_ids),
        "removed_dataset_ids": sorted(p_ids - c_ids) if (prev_ok and curr_ok) else [],
        "warnings": warnings,
    }


def _extract_cv_terms(field: str, raw: Any) -> list[str]:
    if not isinstance(raw, dict):
        return []
    inner = raw.get(field, raw)
    if isinstance(inner, dict):
        return sorted(str(k) for k in inner if k and k != "Header")
    if isinstance(inner, list):
        return sorted(str(v) for v in inner if v)
    return []


async def sync_cv(
    project: m.SingleProject = "cmip7",
    *,
    urls: dict[str, str] | None = None,
    cache_dir: Path | None = None,
    proxy: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """D04: Sync official WCRP Controlled Vocabulary JSON with source & version provenance."""
    targets = urls or DEFAULT_CV_URLS[project]
    terms: dict[str, list[str]] = {}
    sources: dict[str, str] = {}
    errors: dict[str, str] = {}
    version: str | None = None
    owns = http_client is None
    client = http_client or make_client(proxy=proxy, timeout=20.0)
    try:
        for field, url in targets.items():
            if not is_safe_http_url(url, allow_private=http_client is not None):
                raise ValueError(f"Unsafe CV URL: {url}")
            try:
                raw = await request_json(client, "GET", url, max_bytes=8 * 1024 * 1024)
            except Exception as exc:
                errors[field] = f"{type(exc).__name__}: {exc}"
                continue
            terms[field] = _extract_cv_terms(field, raw)
            sources[field] = url
            if version is None and isinstance(raw, dict):
                hdr = raw.get("Header") or raw.get("header") or {}
                if isinstance(hdr, dict):
                    raw_ver = hdr.get("CV_collection_version") or hdr.get("version") or ""
                    version = str(raw_ver) or None
    finally:
        if owns:
            await client.aclose()
    if not terms and errors:
        raise RuntimeError(f"Failed to sync {project} CVs: {errors}")
    record: dict[str, Any] = {
        "project": project,
        "cv_version": version or "unknown",
        "synced_at": _now_iso(),
        "sources": sources,
        "terms": terms,
    }
    if errors:
        record["errors"] = errors
    root = _catalog_dir(cache_dir)
    root.mkdir(parents=True, exist_ok=True)
    with file_lock(root / ".catalog.lock"):
        body = json.dumps(record, indent=2, sort_keys=True)
        _atomic_write_json(root / f"cv_{project}.json", body)
    return record


def load_cv(
    project: m.SingleProject = "cmip7", *, cache_dir: Path | None = None
) -> dict[str, Any] | None:
    path = _catalog_dir(cache_dir) / f"cv_{project}.json"
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def classify_terms(
    field: str,
    values: list[str],
    *,
    cv: dict[str, Any] | None = None,
    esgf_values: set[str] | None = None,
    downloadable_values: set[str] | None = None,
) -> list[dict[str, Any]]:
    """D04: Distinguish CV standard definitions, ESGF-indexed entries, and downloadable files."""
    cv_set = set((cv or {}).get("terms", {}).get(field, ()))
    esgf_set = esgf_values or set()
    dl_set = downloadable_values or set()
    return [
        {
            "value": v,
            "in_cv": v in cv_set,
            "in_esgf": v in esgf_set,
            "downloadable": v in dl_set,
            "direct_query_allowed": True,
        }
        for v in values
    ]


class SubscriptionStore:
    """D05: Notify-only dataset release subscriptions with deduplication (never auto-downloads)."""

    def __init__(self, cache_dir: Path | None = None):
        self.root = _catalog_dir(cache_dir)
        self.path = self.root / "subscriptions.json"

    def _read(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file() or self.path.is_symlink():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_unlocked(self, data: dict[str, dict[str, Any]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self.path, json.dumps(data, indent=2, sort_keys=True))

    def add(self, name: str, query: m.Query) -> dict[str, Any]:
        if not name or not name.strip():
            raise ValueError("Subscription name must be non-empty")
        self.root.mkdir(parents=True, exist_ok=True)
        with file_lock(self.root / ".catalog.lock"):
            subs = self._read()
            key = name.strip()
            q_dump = query.model_dump(mode="json")
            prev = subs.get(key)
            prev_d = prev if isinstance(prev, dict) and prev.get("query") == q_dump else None
            created_at = (
                prev_d["created_at"]
                if prev_d is not None and prev_d.get("created_at")
                else _now_iso()
            )
            prev_ids = list(prev_d.get("notified_ids") or []) if prev_d is not None else []
            entry = {
                "name": key,
                "query": q_dump,
                "created_at": created_at,
                "last_checked_at": prev_d.get("last_checked_at") if prev_d is not None else None,
                "notified_ids": prev_ids,
                "auto_download": False,
            }
            subs[key] = entry
            self._write_unlocked(subs)
            return entry

    def list(self) -> list[dict[str, Any]]:
        return list(self._read().values())

    def remove(self, name: str) -> bool:
        self.root.mkdir(parents=True, exist_ok=True)
        with file_lock(self.root / ".catalog.lock"):
            subs = self._read()
            if name not in subs:
                return False
            del subs[name]
            self._write_unlocked(subs)
            return True

    async def check(
        self, fetcher, *, names: Sequence[str] | None = None
    ) -> builtins.list[dict[str, Any]]:
        """Check subscriptions and return deduplicated new releases (never starts downloads)."""
        subs = self._read()
        selected = [subs[n] for n in names if n in subs] if names else list(subs.values())
        reports: list[dict[str, Any]] = []
        updates: dict[str, tuple[set[str], str, bool]] = {}
        for entry in selected:
            q = m.Query.model_validate(entry["query"])
            checked_at = _now_iso()
            try:
                res = await fetcher(q)
            except Exception as exc:
                reports.append({
                    "name": entry["name"],
                    "checked_at": checked_at,
                    "complete": False,
                    "new_count": 0,
                    "new_datasets": [],
                    "error": f"{type(exc).__name__}: {exc}",
                    "auto_download": False,
                })
                continue
            snap = _snapshot_from_search(res, node="auto")
            seen = set(entry.get("notified_ids") or ())
            new_ds = [d for d in snap["datasets"] if d["id"] not in seen]
            updates[entry["name"]] = ({d["id"] for d in new_ds}, checked_at, snap["complete"])
            reports.append({
                "name": entry["name"],
                "checked_at": checked_at,
                "complete": snap["complete"],
                "new_count": len(new_ds),
                "new_datasets": new_ds,
                "auto_download": False,
            })
        if updates:
            self.root.mkdir(parents=True, exist_ok=True)
            with file_lock(self.root / ".catalog.lock"):
                fresh = self._read()
                for n, (added_ids, checked_at, complete) in updates.items():
                    if n in fresh:
                        cur_seen = set(fresh[n].get("notified_ids") or ())
                        fresh[n]["notified_ids"] = sorted(cur_seen | added_ids)
                        fresh[n]["last_checked_at"] = checked_at
                        fresh[n]["last_complete"] = complete
                self._write_unlocked(fresh)
        return reports


def query_offline_cache(
    query: m.Query, *, cache_dir: Path | None = None, ttl_seconds: int = DEFAULT_CATALOG_TTL
) -> dict[str, Any]:
    """D07: Query locally cached catalog snapshots offline with explicit coverage & limitations."""
    unsupported = [
        name
        for name, flag in (
            ("requirements", bool(query.requirements)),
            ("require_complete", bool(query.require_complete)),
            ("probe_missing", bool(query.probe_missing)),
            ("with_cell_measures", bool(query.with_cell_measures)),
            ("solr_search", bool(query.solr_search)),
        )
        if flag
    ]
    if unsupported:
        raise ValueError(f"Offline cache query does not support: {', '.join(unsupported)}.")
    root = _catalog_dir(cache_dir)
    loaded: list[tuple[float, int, dict[str, Any]]] = []
    for sp in root.glob("snap_*.json") if root.is_dir() else ():
        if sp.is_symlink():
            continue
        try:
            st = sp.stat()
            snap = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(snap, dict):
            continue
        fts = float(snap.get("fetched_ts") or 0.0)
        loaded.append((fts, st.st_mtime_ns, snap))
    loaded.sort(key=lambda item: (item[0], item[1]), reverse=True)
    seen_ids: set[str] = set()
    matched: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    now = time.time()
    q_years = m.parse_year_range(query.years) if query.years else None
    filter_fields = (
        "source_id",
        "experiment_id",
        "variable_id",
        "table_id",
        "frequency",
        "realm",
        "variant_label",
        "grid_label",
        "institution_id",
        "activity_id",
        "branding_suffix",
        "region",
    )
    active = {f: set(getattr(query, f)) for f in filter_fields if getattr(query, f)}
    for fts, _mtime, snap in loaded:
        if query.project != "all" and snap.get("project") not in (query.project, "all"):
            continue
        sq = snap.get("query") or {}
        if query.latest and not sq.get("latest", True):
            continue
        if not query.retracted and sq.get("retracted", False):
            continue
        if q_years is not None and (sy_raw := sq.get("years")):
            s_yr = m.parse_year_range(str(sy_raw))
            if s_yr is not None and (s_yr[1] < q_years[0] or s_yr[0] > q_years[1]):
                continue
        age = max(0.0, now - fts)
        coverage.append({
            "project": snap.get("project"),
            "node": snap.get("node"),
            "source": snap.get("source"),
            "fetched_at": snap.get("fetched_at"),
            "complete": bool(snap.get("complete")),
            "stale": age > ttl_seconds,
        })
        for ds in snap.get("datasets") or ():
            did = ds.get("id")
            if not did or did in seen_ids:
                continue
            if query.project != "all" and ds.get("project") != query.project:
                continue
            if not all(
                (any(x in vals for x in v) if isinstance(v := ds.get(f), list) else v in vals)
                for f, vals in active.items()
            ):
                continue
            if q_years is not None:
                sy, ey = _parse_dt_year(ds.get("start_datetime")), _parse_dt_year(
                    ds.get("end_datetime")
                )
                if sy is not None and ey is not None and not (
                    sy <= ey and sy <= q_years[1] and ey >= q_years[0]
                ):
                    continue
            seen_ids.add(did)
            matched.append(ds)
    if query.one_member:
        recs = [
            m.DatasetRecord.model_construct(
                id=d["id"],
                project=d.get("project") or "cmip7",
                source_id=d.get("source_id"),
                experiment_id=d.get("experiment_id"),
                variable_id=d.get("variable_id"),
                table_id=d.get("table_id"),
                frequency=d.get("frequency"),
                branding_suffix=d.get("branding_suffix"),
                region=d.get("region"),
                grid_label=d.get("grid_label"),
                variant_label=d.get("variant_label"),
            )
            for d in matched
        ]
        keep = {r.id for r in select_one_member(recs)}
        matched = [d for d in matched if d["id"] in keep]
    limited = matched[: query.limit]
    return {
        "offline": True,
        "online_downloadability_verified": False,
        "total_matched": len(matched),
        "returned": len(limited),
        "datasets": limited,
        "coverage": coverage,
        "notices": [
            "Results come from local cached snapshots only; cache hits are NOT verified as "
            "currently online-downloadable."
        ],
    }
