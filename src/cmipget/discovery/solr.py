from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx

from cmipget.core.security import has_control_chars, is_safe_http_url, sanitize_download_urls
from cmipget.discovery.semantics import parse_filename_years
from cmipget.models import USER_AGENT, DatasetRecord, FileAsset, Query
from cmipget.transfer.mirrors import _safe_rel_local_path

DEFAULT_SOLR_ENDPOINTS: tuple[str, ...] = (
    "https://esgf.nci.org.au/esg-search/search",
    "https://esg-dn1.nsc.liu.se/esg-search/search",
    "https://esgf-data.dkrz.de/esg-search/search",
    "https://esgf-node.ipsl.upmc.fr/esg-search/search",
    "https://esgf-node.llnl.gov/esg-search/search",
)


_MAX_SOLR_BYTES = 4 * 1024 * 1024
_MAX_SOLR_SEARCH_BYTES = 16 * 1024 * 1024


def _first_str(val: Any) -> str | None:
    if isinstance(val, list):
        return str(val[0]) if val else None
    return str(val) if val is not None else None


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
    if not filename or has_control_chars(filename):
        return []
    expected_sha = expected_sha256.strip().lower() if expected_sha256 else None
    if not expected_sha and not expected_tracking_id:
        return []
    target_endpoints = DEFAULT_SOLR_ENDPOINTS if endpoints is None else endpoints
    if not target_endpoints:
        return []
    seen = set(exclude_urls or set())
    params = {
        "project": "CMIP6",
        "type": "File",
        "title": filename,
        "latest": "true",
        "retracted": "false",
        "limit": "20",
        "format": "application/solr+json",
    }

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        proxy=proxy,
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )
    sem = asyncio.Semaphore(5)

    async def _query_ep(ep: str) -> list[str]:
        if not is_safe_http_url(ep):
            return []
        async with sem:
            try:
                async with client.stream(
                    "GET", ep, params=params, timeout=timeout, follow_redirects=False
                ) as resp:
                    if resp.status_code != 200:
                        return []
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        buf.extend(chunk)
                        if len(buf) > _MAX_SOLR_BYTES:
                            return []
                payload = json.loads(bytes(buf))
            except Exception:
                return []
        if not isinstance(payload, dict):
            return []
        resp_obj = payload.get("response")
        if not isinstance(resp_obj, dict):
            return []
        docs = resp_obj.get("docs")
        if not isinstance(docs, list):
            return []

        ep_found: list[str] = []
        local_seen = set(seen)
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            doc_title = _first_str(doc.get("title"))
            if not doc_title or doc_title != filename:
                continue

            doc_sha = _first_str(doc.get("checksum"))
            doc_ctype = (_first_str(doc.get("checksum_type")) or "").strip().lower()
            doc_tid = _first_str(doc.get("tracking_id"))
            is_sha256_field = bool(doc_sha) and doc_ctype in ("", "sha256", "sha-256")
            if expected_sha:
                if is_sha256_field:
                    assert doc_sha is not None
                    if doc_sha.strip().lower() != expected_sha:
                        continue
                elif not (expected_tracking_id and doc_tid and doc_tid == expected_tracking_id):
                    continue
            elif expected_tracking_id:
                if not doc_tid or doc_tid != expected_tracking_id:
                    continue

            for entry in doc.get("url") or []:
                if not isinstance(entry, str):
                    continue
                parts = entry.split("|")
                if len(parts) < 3 or parts[2].strip() != "HTTPServer":
                    continue
                candidate = parts[0].strip()
                if is_safe_http_url(candidate) and candidate not in local_seen:
                    local_seen.add(candidate)
                    ep_found.append(candidate)
        return ep_found

    try:
        pending = {asyncio.create_task(_query_ep(ep)) for ep in target_endpoints}
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    urls = task.result()
                    if urls:
                        return urls
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
    finally:
        if owns_client:
            await client.aclose()

    return []


def _solr_sha256(doc: dict[str, Any]) -> str | None:
    sha = (_first_str(doc.get("checksum")) or "").strip().lower()
    ctype = (_first_str(doc.get("checksum_type")) or "").strip().lower()
    if (
        len(sha) == 64
        and ctype in ("", "sha256", "sha-256")
        and all(c in "0123456789abcdef" for c in sha)
    ):
        return sha
    return None


def _search_params(query: Query) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = [
        ("project", "CMIP6"),
        ("type", "File"),
        ("distrib", "true"),
        ("format", "application/solr+json"),
        ("latest", "true" if query.latest else "false"),
        ("retracted", "true" if query.retracted else "false"),
    ]
    for f in (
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
    ):
        params.extend((f, v) for v in getattr(query, f) if v)

    return params


async def _solr_page(client, ep, params, offset, lim, timeout):
    async with client.stream(
        "GET",
        ep,
        params=[*params, ("offset", str(offset)), ("limit", str(lim))],
        timeout=timeout,
        follow_redirects=False,
    ) as resp:
        resp.raise_for_status()
        buf = bytearray()
        async for chunk in resp.aiter_bytes(chunk_size=65536):
            buf.extend(chunk)
            if len(buf) > _MAX_SOLR_SEARCH_BYTES:
                raise RuntimeError(f"Solr response exceeded {_MAX_SOLR_SEARCH_BYTES} bytes")
    payload = json.loads(bytes(buf))
    resp_obj = payload["response"]
    raw_docs = resp_obj["docs"]
    if not isinstance(raw_docs, list):
        raise ValueError("Invalid Solr docs")

    return raw_docs, resp_obj.get("numFound")


def _file_urls(doc, query):
    if any(
        (_first_str(doc.get(key)) or "").lower() == str(not requested).lower()
        for key, requested in (("latest", query.latest), ("retracted", query.retracted))
    ):
        return None
    fn = _first_str(doc.get("title"))
    bad_fn = (
        not fn
        or not fn.endswith(".nc")
        or has_control_chars(fn)
        or "/" in fn
        or "\\" in fn
        or ".." in fn
        or any(c.isspace() for c in fn)
    )
    if bad_fn or fn is None:
        return None
    raw_urls = [
        parts[0].strip()
        for e in (doc.get("url") or [])
        if isinstance(e, str)
        and len(parts := e.split("|")) >= 3
        and parts[2].strip().lower() == "httpserver"
    ]
    clean_urls, _ = sanitize_download_urls(raw_urls, filename=fn, allow_private=False)
    if not clean_urls:
        return None

    return fn, clean_urls


def _dataset(doc, fn) -> DatasetRecord:
    raw_ds = _first_str(doc.get("dataset_id"))
    ds_id = raw_ds.split("|", 1)[0].strip() if raw_ds else ""
    # Solr may report file version 1 for a dated CMIP6 dataset.
    suffix = ds_id.rsplit(".", 1)[-1]
    ver = suffix if re.fullmatch(r"v[0-9]+", suffix) else _first_str(doc.get("version"))
    if ver and ver.isdigit():
        ver = f"v{ver}"
    src = _first_str(doc.get("source_id"))
    exp = _first_str(doc.get("experiment_id"))
    var = _first_str(doc.get("variable_id"))
    tbl, freq = _first_str(doc.get("table_id")), _first_str(doc.get("frequency"))
    rlzn = _first_str(doc.get("variant_label")) or _first_str(doc.get("member_id"))
    grid, inst = _first_str(doc.get("grid_label")), _first_str(doc.get("institution_id"))
    raw_acts, raw_realms = doc.get("activity_id"), doc.get("realm")
    acts = (
        [str(x) for x in raw_acts if x]
        if isinstance(raw_acts, list)
        else ([str(raw_acts)] if raw_acts else [])
    )
    realms = (
        [str(x) for x in raw_realms if x]
        if isinstance(raw_realms, list)
        else ([str(raw_realms)] if raw_realms else [])
    )
    if not ds_id:
        parts = [
            p
            for p in (
                "CMIP6",
                acts[0] if acts else None,
                inst,
                src,
                exp,
                rlzn,
                tbl,
                var,
                grid,
                ver,
            )
            if p
        ]
        ds_id = ".".join(parts) if len(parts) > 1 else f"CMIP6.solr.{fn}"

    return DatasetRecord(
        id=ds_id,
        project="cmip6",
        source_id=src,
        experiment_id=exp,
        variable_id=var,
        table_id=tbl,
        frequency=freq,
        realm=realms,
        variant_label=rlzn,
        grid_label=grid,
        activity_id=acts,
        institution_id=inst,
        version=ver,
        discovery_node="solr",
    )


def _add_file(fmap, doc, ds_id, fn, clean_urls):
    sha = _solr_sha256(doc)
    sz_val = doc.get("size")
    sz_raw = sz_val[0] if isinstance(sz_val, list) and sz_val else sz_val
    size_b = None
    if isinstance(sz_raw, int) and not isinstance(sz_raw, bool) and sz_raw >= 0:
        size_b = sz_raw
    elif isinstance(sz_raw, float) and sz_raw.is_integer() and sz_raw >= 0:
        size_b = int(sz_raw)
    tid = _first_str(doc.get("tracking_id"))
    lp = (
        _safe_rel_local_path(f"{ds_id.replace('.', '/')}/{fn}")
        if ds_id.startswith("CMIP6.")
        else None
    )
    yr = parse_filename_years(fn)

    if fn in fmap:
        ex = fmap[fn]
        if ex.sha256 and sha and ex.sha256.lower() != sha:
            return
        merged, _ = sanitize_download_urls(
            [ex.href, *ex.alternate_urls, *clean_urls], filename=fn, allow_private=False
        )
        if merged:
            ex.href, ex.alternate_urls = merged[0], merged[1:]
        ex.sha256 = ex.sha256 or sha
        ex.size_bytes = ex.size_bytes if ex.size_bytes is not None else size_b
        ex.tracking_id = ex.tracking_id or tid
        ex.local_path = ex.local_path or lp
    else:
        fmap[fn] = FileAsset(
            filename=fn,
            href=clean_urls[0],
            alternate_urls=clean_urls[1:],
            size_bytes=size_b,
            sha256=sha,
            local_path=lp,
            tracking_id=tid,
            node=_first_str(doc.get("data_node")),
            start_year=yr[0] if yr else None,
            end_year=yr[1] if yr else None,
            source="solr",
        )


def _datasets(docs_collected, query) -> list[DatasetRecord]:
    datasets_by_id: dict[str, DatasetRecord] = {}
    files_by_ds: dict[str, dict[str, FileAsset]] = {}
    for doc in docs_collected:
        candidate = _file_urls(doc, query)
        if candidate is None:
            continue
        fn, urls = candidate
        ds = _dataset(doc, fn)
        datasets_by_id.setdefault(ds.id, ds)
        _add_file(files_by_ds.setdefault(ds.id, {}), doc, ds.id, fn, urls)
    out: list[DatasetRecord] = []
    for ds_id, ds in datasets_by_id.items():
        flist = list(files_by_ds[ds_id].values())
        if flist:
            szs = [f.size_bytes for f in flist if f.size_bytes is not None]
            ds.files = flist
            ds.total_size_bytes = sum(szs) if szs else None
            out.append(ds)
    return out


async def search_solr_datasets(
    query: Query,
    *,
    health: dict[str, dict[str, int]] | None = None,
    proxy: str | None = None,
    timeout: float = 15.0,
    max_files: int = 2000,
    endpoints: tuple[str, ...] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[list[DatasetRecord], list[str]]:
    """Query CMIP6 ESGF Solr file index to supplement STAC coverage gaps."""
    target_endpoints = DEFAULT_SOLR_ENDPOINTS if endpoints is None else endpoints
    if not target_endpoints or max_files <= 0:
        return [], []

    params = _search_params(query)
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        proxy=proxy,
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )
    docs_collected: list[dict[str, Any]] = []
    any_ok = False
    last_err: Exception | None = None
    try:
        # shortcut: stops at first endpoint returning docs up to max_files
        for ep in target_endpoints:
            if not is_safe_http_url(ep):
                continue
            ep_docs: list[dict[str, Any]] = []
            offset, ep_ok = 0, True
            while len(ep_docs) < max_files:
                lim = min(500, max_files - len(ep_docs))
                try:
                    raw_docs, nf = await _solr_page(client, ep, params, offset, lim, timeout)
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
                break
    finally:
        if owns_client:
            await client.aclose()

    if not any_ok:
        return [], [f"CMIP6 Solr search failed on all endpoints ({last_err})."]

    return _datasets(docs_collected, query), []
