from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

from cmipget import models as m
from cmipget.core.paths import is_safe_nc_name, safe_rel_path
from cmipget.core.security import has_control_chars, is_safe_http_url, sanitize_download_urls
from cmipget.discovery.nodes import _HttpClientOwner, request_json
from cmipget.discovery.parsing import _as_list, _as_str
from cmipget.discovery.semantics import parse_filename_years

DEFAULT_SOLR_ENDPOINTS: tuple[str, ...] = (
    "https://esgf.nci.org.au/esg-search/search",
    "https://esg-dn1.nsc.liu.se/esg-search/search",
    "https://esgf-data.dkrz.de/esg-search/search",
    "https://esgf-node.ipsl.upmc.fr/esg-search/search",
    "https://esgf-node.llnl.gov/esg-search/search",
)
_MAX_SOLR_BYTES, _MAX_SOLR_SEARCH_BYTES = 4 * 1024 * 1024, 16 * 1024 * 1024
_SHA256_RE, _VER_SUFFIX_RE = re.compile(r"[0-9a-f]{64}"), re.compile(r"v[0-9]+")
_SOLR_ATTRS = (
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
)
_DS_STR_FIELDS = (
    "source_id",
    "experiment_id",
    "variable_id",
    "table_id",
    "frequency",
    "grid_label",
    "institution_id",
)


def _httpserver_urls(doc: dict[str, Any]) -> list[str]:
    return [
        p[0].strip()
        for e in (doc.get("url") or [])
        if isinstance(e, str)
        and len(p := e.split("|")) >= 3
        and p[2].strip().lower() == "httpserver"
    ]


async def lookup_solr_replicas(
    filename: str,
    *,
    expected_sha256: str | None = None,
    expected_tracking_id: str | None = None,
    exclude_urls: set[str] | None = None,
    proxy: str | None = None,
    timeout: float = 8.0,
    endpoints: tuple[str, ...] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> list[str]:
    """Query legacy ESGF Solr endpoints for checksum/tracking_id-verified HTTPServer replicas."""
    exp_sha = expected_sha256.strip().lower() if expected_sha256 else None
    eps = DEFAULT_SOLR_ENDPOINTS if endpoints is None else endpoints
    if (
        not filename
        or has_control_chars(filename)
        or (not exp_sha and not expected_tracking_id)
        or not eps
    ):
        return []
    seen = set(exclude_urls or ())
    params = {
        "project": "CMIP6",
        "type": "File",
        "title": filename,
        "latest": "true",
        "retracted": "false",
        "limit": "20",
        "format": "application/solr+json",
    }
    owner, sem = _HttpClientOwner(proxy, timeout, http_client), asyncio.Semaphore(5)
    client = owner._get_client()

    async def _query_ep(ep: str) -> list[str]:
        if not is_safe_http_url(ep):
            return []
        async with sem:
            try:
                payload = await request_json(
                    client, "GET", ep, params=params, timeout=timeout, max_bytes=_MAX_SOLR_BYTES
                )
            except Exception:
                return []
        ro = payload.get("response") if isinstance(payload, dict) else None
        if not isinstance(docs := (ro.get("docs") if isinstance(ro, dict) else None), list):
            return []
        found, local_seen = [], set(seen)
        for doc in docs:
            if not isinstance(doc, dict) or _as_str(doc.get("title")) != filename:
                continue
            d_sha, d_tid = _as_str(doc.get("checksum")), _as_str(doc.get("tracking_id"))
            d_ct = (_as_str(doc.get("checksum_type")) or "").strip().lower()
            if exp_sha:
                if d_sha and d_ct in ("", "sha256", "sha-256"):
                    if d_sha.strip().lower() != exp_sha:
                        continue
                elif not (expected_tracking_id and d_tid == expected_tracking_id):
                    continue
            elif d_tid != expected_tracking_id:
                continue
            for cand in _httpserver_urls(doc):
                if is_safe_http_url(cand) and cand not in local_seen:
                    local_seen.add(cand)
                    found.append(cand)
        return found

    try:
        pending = {asyncio.create_task(_query_ep(ep)) for ep in eps}
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if urls := task.result():
                        return urls
        finally:
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
    finally:
        await owner.aclose()
    return []


def _solr_sha256(doc: dict[str, Any]) -> str | None:
    sha = (_as_str(doc.get("checksum")) or "").strip().lower()
    ct = (_as_str(doc.get("checksum_type")) or "").strip().lower()
    return sha if ct in ("", "sha256", "sha-256") and _SHA256_RE.fullmatch(sha) else None


def _dataset(doc: dict[str, Any], fn: str, ds_id: str) -> m.DatasetRecord:
    sfx = ds_id.rsplit(".", 1)[-1]
    ver = sfx if _VER_SUFFIX_RE.fullmatch(sfx) else _as_str(doc.get("version"))
    ver = f"v{ver}" if ver and ver.isdigit() else ver
    vals = {k: _as_str(doc.get(k)) for k in _DS_STR_FIELDS}
    rlzn = _as_str(doc.get("variant_label")) or _as_str(doc.get("member_id"))
    acts = [x for x in _as_list(doc.get("activity_id")) if x]
    realms = [x for x in _as_list(doc.get("realm")) if x]
    if not ds_id:
        parts = [
            p
            for p in (
                "CMIP6",
                acts[0] if acts else None,
                vals["institution_id"],
                vals["source_id"],
                vals["experiment_id"],
                rlzn,
                vals["table_id"],
                vals["variable_id"],
                vals["grid_label"],
                ver,
            )
            if p
        ]
        ds_id = ".".join(parts) if len(parts) > 1 else f"CMIP6.solr.{fn}"
    return m.DatasetRecord(
        id=ds_id,
        project="cmip6",
        realm=realms,
        variant_label=rlzn,
        activity_id=acts,
        version=ver,
        discovery_node="solr",
        **vals,
    )


def _add_file(
    fmap: dict[str, m.FileAsset], doc: dict[str, Any], ds_id: str, fn: str, urls: list[str]
) -> None:
    sha, sv = _solr_sha256(doc), doc.get("size")
    sr = sv[0] if isinstance(sv, list) and sv else sv
    size_b: int | None = None
    if isinstance(sr, str) and sr.strip().isdigit():
        size_b = int(sr.strip())
    elif not isinstance(sr, bool) and (
        (isinstance(sr, int) and sr >= 0) or (isinstance(sr, float) and sr.is_integer() and sr >= 0)
    ):
        size_b = int(sr)
    tid = _as_str(doc.get("tracking_id"))
    rel = (
        safe_rel_path(f"{ds_id.replace('.', '/')}/{fn}", strict=True)
        if ds_id.startswith("CMIP6.")
        else None
    )
    lp = rel.as_posix() if rel else None
    if ex := fmap.get(fn):
        if ex.sha256 and sha and ex.sha256.lower() != sha:
            return
        merged, _ = sanitize_download_urls(
            [ex.href, *ex.alternate_urls, *urls], filename=fn, allow_private=False
        )
        if merged:
            ex.href, ex.alternate_urls = merged[0], merged[1:]
        ex.sha256, ex.tracking_id = ex.sha256 or sha, ex.tracking_id or tid
        ex.local_path = ex.local_path or lp
        if ex.size_bytes is None:
            ex.size_bytes = size_b
        return
    yr = parse_filename_years(fn)
    fmap[fn] = m.FileAsset(
        filename=fn,
        href=urls[0],
        alternate_urls=urls[1:],
        size_bytes=size_b,
        sha256=sha,
        local_path=lp,
        tracking_id=tid,
        node=_as_str(doc.get("data_node")),
        start_year=yr[0] if yr else None,
        end_year=yr[1] if yr else None,
        source="solr",
    )


def _datasets(docs: list[dict[str, Any]], query: m.Query) -> list[m.DatasetRecord]:
    by_id: dict[str, m.DatasetRecord] = {}
    files_by_ds: dict[str, dict[str, m.FileAsset]] = {}
    for doc in docs:
        if query.latest and (_as_str(doc.get("latest")) or "").lower() == "false":
            continue
        if not query.retracted and (_as_str(doc.get("retracted")) or "").lower() == "true":
            continue
        if not (fn := _as_str(doc.get("title"))) or not is_safe_nc_name(fn):
            continue
        urls, _ = sanitize_download_urls(_httpserver_urls(doc), filename=fn, allow_private=False)
        if not urls:
            continue
        raw_ds = _as_str(doc.get("dataset_id"))
        ds_id = raw_ds.split("|", 1)[0].strip() if raw_ds else ""
        if not ds_id or ds_id not in by_id:
            ds = _dataset(doc, fn, ds_id)
            ds_id = ds.id
            by_id.setdefault(ds_id, ds)
        _add_file(files_by_ds.setdefault(ds_id, {}), doc, ds_id, fn, urls)
    out = []
    for ds_id, ds in by_id.items():
        if flist := list(files_by_ds[ds_id].values()):
            all_known = all(f.size_bytes is not None for f in flist)
            ds.files = flist
            ds.total_size_bytes = sum(f.size_bytes or 0 for f in flist) if all_known else None
            out.append(ds)
    return out


async def search_solr_datasets(
    query: m.Query,
    *,
    health: dict[str, dict[str, int]] | None = None,
    proxy: str | None = None,
    timeout: float = 15.0,
    max_files: int = 2000,
    endpoints: tuple[str, ...] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[list[m.DatasetRecord], list[str]]:
    """Query CMIP6 ESGF Solr file index to supplement STAC coverage gaps."""
    eps = DEFAULT_SOLR_ENDPOINTS if endpoints is None else endpoints
    if not eps or max_files <= 0:
        return [], []
    params = [
        ("project", "CMIP6"),
        ("type", "File"),
        ("distrib", "true"),
        ("format", "application/solr+json"),
        *(("latest", "true") for _ in range(int(query.latest))),
        *(("retracted", "false") for _ in range(int(not query.retracted))),
        *((f, v) for f in _SOLR_ATTRS for v in getattr(query, f) if v),
    ]
    owner = _HttpClientOwner(proxy, timeout, http_client)
    client = owner._get_client()
    docs_collected: list[dict[str, Any]] = []
    any_ok, last_err = False, None
    trunc_info: tuple[int, int] | None = None
    try:
        for ep in eps:
            if not is_safe_http_url(ep):
                continue
            ep_docs: list[dict[str, Any]] = []
            offset, ep_ok, ep_nf = 0, True, None
            while len(ep_docs) < max_files:
                lim = min(500, max_files - len(ep_docs))
                try:
                    p = [*params, ("offset", str(offset)), ("limit", str(lim))]
                    payload = await request_json(
                        client, "GET", ep, params=p, timeout=timeout,
                        max_bytes=_MAX_SOLR_SEARCH_BYTES,
                    )
                    ro = payload["response"]
                    if not isinstance(raw_docs := ro["docs"], list):
                        raise ValueError("Invalid Solr docs")
                    nf = ro.get("numFound")
                    if isinstance(nf, int):
                        ep_nf = nf
                except Exception as exc:
                    last_err, ep_ok = exc, False
                    break
                page = [d for d in raw_docs[:lim] if isinstance(d, dict)]
                ep_docs.extend(page)
                offset += len(page)
                if not page or len(page) < lim or (isinstance(nf, int) and offset >= nf):
                    break
            if health is not None:
                stats = health.setdefault("solr:" + str(httpx.URL(ep).host), {"ok": 0, "failed": 0})
                stats["ok" if ep_ok else "failed"] += 1
            any_ok |= ep_ok
            if ep_ok and ep_docs:
                docs_collected = ep_docs
                if ep_nf is not None and offset < ep_nf:
                    trunc_info = (len(ep_docs), ep_nf)
                break
    finally:
        await owner.aclose()
    if not any_ok:
        return [], [f"CMIP6 Solr search failed on all endpoints ({last_err})."]
    ds_list = _datasets(docs_collected, query)
    notices: list[str] = []
    if trunc_info is not None:
        got_n, total_n = trunc_info
        for ds in ds_list:
            ds.total_size_bytes = None
        notices.append(
            f"CMIP6 Solr search truncated at {got_n} of {total_n} matching files; "
            "dataset file lists and sizes may be incomplete."
        )
    return ds_list, notices
