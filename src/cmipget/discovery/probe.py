from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlparse

import httpx

from cmipget import models as m
from cmipget.core.paths import is_safe_nc_name, safe_rel_path
from cmipget.core.security import has_control_chars, is_safe_http_url, same_origin
from cmipget.discovery.nodes import gather_bounded, read_capped, stream_same_origin
from cmipget.discovery.semantics import parse_filename_years

_THREDDS_RE = re.compile(r"^(https?://[^/]+)(.*?/thredds)/fileServer/(.+)/[^/]+\.nc$")
_PREFIX_RE = re.compile(r"^(?P<p>.+_)\d{4}(?:\d{2,10})?-\d{4}(?:\d{2,10})?(?:-clim)?\.nc$")
_SPAN_RE = re.compile(
    r"^(?P<p>.+_)(?P<sy>\d{4})(?P<sr>(?:\d{2})?)-(?P<ey>\d{4})(?P<er>(?:\d{2})?)\.nc$"
)
_CRANGE_RE = re.compile(r"^bytes\s+\d+-\d+/(\d+)$", re.IGNORECASE)
_MAX_CAT_BYTES = 2 * 1024 * 1024
_REJECTED_CTYPES = ("text/", "application/xhtml", "application/xml", "application/json")

def _dataset_file_prefix(files: list[m.FileAsset]) -> str | None:
    if not (prefixes := [mt.group("p") for f in files if (mt := _PREFIX_RE.match(f.filename))]):
        return None
    common = prefixes[0]
    for p in prefixes[1:]:
        while common and not p.startswith(common):
            common = common[:-1]
    if not common.endswith("_"):
        common = common[: common.rfind("_") + 1] if "_" in common else ""
    return common if len(common) >= 8 else None

def _assert_safe_xml(raw_xml: bytes) -> None:
    parser = expat.ParserCreate()
    def _forbid(*_a: object, **_kw: object) -> None:
        raise ValueError("XML DOCTYPE/ENTITY declarations are disallowed.")
    for a in ("StartDoctypeDeclHandler", "EntityDeclHandler",
              "UnparsedEntityDeclHandler", "NotationDeclHandler"):
        setattr(parser, a, _forbid)
    parser.Parse(raw_xml, True)

async def _read_xml_capped(
    client: httpx.AsyncClient, url: str, notices: list[str] | None = None
) -> bytes | None:
    try:
        async with stream_same_origin(
            client, "GET", url, headers={"Accept-Encoding": "identity"}
        ) as resp:
            cenc = resp.headers.get("content-encoding", "").strip().lower()
            if resp.status_code != 200 or (cenc and cenc != "identity"):
                return None
            return await read_capped(resp, _MAX_CAT_BYTES, raw=True)
    except ValueError:
        if notices is not None:
            msg = (f"THREDDS catalog on {httpx.URL(url).host} exceeded {_MAX_CAT_BYTES} bytes. "
                   "Unindexed files may be missing.")
            if msg not in notices:
                notices.append(msg)
        return None
    except Exception:
        return None

def _valid_clen(headers: httpx.Headers) -> tuple[bool, int | None]:
    if (raw := headers.get("content-length")) is None:
        return True, None
    return (True, int(s)) if (s := raw.strip()).isdigit() and int(s) > 0 else (False, None)

async def _probe_head_size(client: httpx.AsyncClient, url: str) -> tuple[bool, int | None]:
    def _bad(h: httpx.Headers) -> bool:
        return h.get("content-type", "").strip().lower().startswith(_REJECTED_CTYPES)
    try:
        async with stream_same_origin(client, "HEAD", url) as resp:
            status, headers = resp.status_code, resp.headers
        if status == 200:
            return (False, None) if _bad(headers) else _valid_clen(headers)
        if status in (405, 501):
            async with stream_same_origin(client, "GET", url, headers={"Range": "bytes=0-0"}) as r2:
                if _bad(r2.headers):
                    return False, None
                if r2.status_code == 206:
                    mt = _CRANGE_RE.match(r2.headers.get("content-range", "").strip())
                    sz = int(mt.group(1)) if mt else None
                    return (False, None) if sz == 0 else (True, sz)
                if r2.status_code == 200:
                    return _valid_clen(r2.headers)
    except Exception:
        return False, None
    return False, None

def _make_asset(fname: str, href: str, size: int | None, source: str) -> m.FileAsset:
    yr = parse_filename_years(fname)
    return m.FileAsset(
        filename=fname, href=href, size_bytes=size, sha256=None, node=urlparse(href).netloc,
        start_year=yr[0] if yr else None, end_year=yr[1] if yr else None,
        source=source,  # type: ignore[arg-type]
    )

async def probe_thredds_catalog(
    dataset: m.DatasetRecord, client: httpx.AsyncClient, *,
    max_head_probes: int = 20, notices: list[str] | None = None,
) -> list[m.FileAsset]:
    """Probe THREDDS catalog.xml siblings for unindexed .nc files with matching prefix."""
    if not (prefix := _dataset_file_prefix(dataset.files)):
        return []
    existing, targets, seen = {f.filename for f in dataset.files}, [], set()
    for f in dataset.files:
        for u in (f.href, *f.alternate_urls):
            if mt := _THREDDS_RE.match(u):
                o, pfx, dp = mt.groups()
                cu = f"{o}{pfx}/catalog/{dp}/catalog.xml"
                if cu not in seen:
                    seen.add(cu)
                    targets.append((o, pfx, cu))
    discovered, head_count = [], 0
    for origin, pfx, cat_url in targets:
        if head_count >= max_head_probes:
            break
        if not (raw_xml := await _read_xml_capped(client, cat_url, notices)):
            continue
        try:
            _assert_safe_xml(raw_xml)
            root = ET.fromstring(raw_xml)
        except (ValueError, ET.ParseError, expat.ExpatError):
            continue
        sbase = f"{pfx}/fileServer/"
        for el in root.iter():
            if el.tag.rsplit("}", 1)[-1] == "service" and (
                el.attrib.get("serviceType") == "HTTPServer"
            ):
                b = el.attrib.get("base")
                if (b and not has_control_chars(b) and not any(c in b for c in " \t\r\n?#%\\")
                        and ".." not in PurePosixPath(b).parts):
                    sbase = b
                break
        cands, queued = [], set()
        for el in root.iter():
            if head_count + len(cands) >= max_head_probes:
                break
            if el.tag.rsplit("}", 1)[-1] != "dataset" or not (up := el.attrib.get("urlPath")):
                continue
            name = el.attrib.get("name") or up.rsplit("/", 1)[-1]
            rel = None if "\\" in up else safe_rel_path(up.lstrip("/"), strict=True)
            if (not is_safe_nc_name(name) or name in existing or name in queued
                    or not name.startswith(prefix) or rel is None or rel.name != name):
                continue
            furl = urljoin(origin.rstrip("/") + "/", f"{sbase.strip('/')}/{up.lstrip('/')}")
            if is_safe_http_url(furl) and same_origin(furl, cat_url):
                queued.add(name)
                cands.append((name, furl))
        head_count += len(cands)
        res = await gather_bounded(8, cands, lambda p: _probe_head_size(client, p[1]))
        for (name, furl), (ok, sz) in zip(cands, res, strict=True):
            if ok:
                existing.add(name)
                discovered.append(_make_asset(name, furl, sz, "catalog_probe"))
    return discovered

def _gap_cand(pdir: str, prefix: str, kind: str, sample: str,
              existing: set[str], queued: set[str], cs: int, ce: int) -> tuple[str, str] | None:
    if kind == "Y":
        span = f"{cs:04d}-{ce:04d}"
    else:
        sy, sm, ey, em = *divmod(cs, 12), *divmod(ce, 12)
        span = f"{sy:04d}{sm + 1:02d}-{ey:04d}{em + 1:02d}"
    fn = f"{prefix}{span}.nc"
    u = f"{pdir}/{fn}"
    return (fn, u) if (fn not in existing and fn not in queued and is_safe_nc_name(fn)
                       and is_safe_http_url(u) and same_origin(u, sample)) else None

async def probe_time_gaps(
    dataset: m.DatasetRecord, client: httpx.AsyncClient, *, max_guesses: int = 10
) -> list[m.FileAsset]:
    """Guess & probe interior time-gap filenames when a dataset has >=2 span files."""
    groups: dict[tuple[str, str, str], list[tuple[int, int, m.FileAsset]]] = {}
    existing = {f.filename for f in dataset.files}
    for f in dataset.files:
        if not is_safe_nc_name(f.filename) or "/" not in f.href:
            continue
        ph = urlparse(f.href)
        if ph.query or ph.fragment or not (mt := _SPAN_RE.match(f.filename)):
            continue
        sr, er = mt.group("sr"), mt.group("er")
        if len(sr) != len(er):
            continue
        sy, ey = int(mt.group("sy")), int(mt.group("ey"))
        si = sy if not sr else (sy * 12 + int(sr) - 1 if 1 <= int(sr) <= 12 else None)
        ei = ey if not er else (ey * 12 + int(er) - 1 if 1 <= int(er) <= 12 else None)
        if si is not None and ei is not None and si <= ei:
            key = (f.href.rsplit("/", 1)[0], mt.group("p"), "YM" if sr else "Y")
            groups.setdefault(key, []).append((si, ei, f))
    discovered, probes = [], 0
    for (pdir, prefix, kind), entries in groups.items():
        if len(entries) < 2 or probes >= max_guesses:
            continue
        sample = entries[0][2].href
        entries.sort(key=lambda t: (t[0], t[1]))
        durs = sorted(e - s + 1 for s, e, _ in entries)
        if (step := durs[len(durs) // 2]) <= 0:
            continue
        max_end = entries[0][1]
        for ns, ne, _ in entries[1:]:
            if ns <= max_end + 1:
                max_end = max(max_end, ne)
                continue
            gs, ge, max_end = max_end + 1, ns - 1, max(max_end, ne)
            spans, cur = [], gs
            while cur <= ge and len(spans) < max_guesses:
                ce = min(cur + step - 1, ge)
                spans.append((cur, ce))
                cur = ce + 1
            cands, queued = [], set()
            for cs, ce in spans:
                if probes + len(cands) >= max_guesses:
                    break
                if c := _gap_cand(pdir, prefix, kind, sample, existing, queued, cs, ce):
                    queued.add(c[0])
                    cands.append(c)
            probes += len(cands)
            hits = 0
            res = await gather_bounded(8, cands, lambda p: _probe_head_size(client, p[1]))
            for (fn, u), (ok, sz) in zip(cands, res, strict=True):
                if ok:
                    hits += 1
                    existing.add(fn)
                    discovered.append(_make_asset(fn, u, sz, "guessed"))
            if hits == 0 and (gs, ge) not in spans and probes < max_guesses:
                if c := _gap_cand(pdir, prefix, kind, sample, existing, set(), gs, ge):
                    probes += 1
                    ok, sz = await _probe_head_size(client, c[1])
                    if ok:
                        existing.add(c[0])
                        discovered.append(_make_asset(c[0], c[1], sz, "guessed"))
    return discovered

async def probe_dataset_missing(
    dataset: m.DatasetRecord, client: httpx.AsyncClient, notices: list[str] | None = None
) -> tuple[m.DatasetRecord, int, int]:
    """Run catalog.xml probing first, then bounded interior time-gap probing."""
    cat = await probe_thredds_catalog(dataset, client, notices=notices)
    upd = [*dataset.files, *cat]
    gap = await probe_time_gaps(dataset.model_copy(update={"files": upd}), client)
    if not cat and not gap:
        return dataset, 0, 0
    all_f = [*upd, *gap]
    sz = (sum(f.size_bytes or 0 for f in all_f)
          if all(f.size_bytes is not None for f in all_f) else None)
    starts = [f.start_year for f in all_f if f.start_year is not None]
    ends = [f.end_year for f in all_f if f.end_year is not None]
    patch: dict[str, object] = {"files": all_f, "total_size_bytes": sz}
    if starts:
        s_dt = dataset.start_datetime or ""
        cur_s = int(s_dt[:4]) if s_dt[:4].isdigit() else None
        if cur_s is None or min(starts) < cur_s:
            patch["start_datetime"] = f"{min(starts):04d}-01-01"
    if ends:
        e_dt = dataset.end_datetime or ""
        cur_e = int(e_dt[:4]) if e_dt[:4].isdigit() else None
        if cur_e is None or max(ends) > cur_e:
            patch["end_datetime"] = f"{max(ends):04d}-12-31"
    return dataset.model_copy(update=patch), len(cat), len(gap)
