from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlparse

import httpx

from cmipget.core.security import has_control_chars, is_safe_http_url, same_origin
from cmipget.discovery.semantics import parse_filename_years
from cmipget.models import DatasetRecord, FileAsset

_THREDDS_FILESERVER_RE = re.compile(r"^(https?://[^/]+)(.*?/thredds)/fileServer/(.+)/[^/]+\.nc$")
_GENERAL_PREFIX_RE = re.compile(
    r"^(?P<prefix>.+_)\d{4}(?:\d{2,10})?-\d{4}(?:\d{2,10})?(?:-clim)?\.nc$"
)
_SPAN_RE = re.compile(
    r"^(?P<prefix>.+_)(?P<s_year>\d{4})(?P<s_rest>(?:\d{2})?)-(?P<e_year>\d{4})(?P<e_rest>(?:\d{2})?)\.nc$"
)
_CONTENT_RANGE_TOTAL_RE = re.compile(r"^bytes\s+\d+-\d+/(\d+)$", re.IGNORECASE)
_MAX_CATALOG_BYTES = 2 * 1024 * 1024
_REJECTED_CONTENT_PREFIXES = (
    "text/",
    "application/xhtml",
    "application/xml",
    "application/json",
)


def _dataset_file_prefix(files: list[FileAsset]) -> str | None:
    prefixes: list[str] = []
    for f in files:
        m = _GENERAL_PREFIX_RE.match(f.filename)
        if m:
            prefixes.append(m.group("prefix"))
    if not prefixes:
        return None
    common = prefixes[0]
    for p in prefixes[1:]:
        while common and not p.startswith(common):
            common = common[:-1]
    if not common.endswith("_"):
        idx = common.rfind("_")
        if idx < 0:
            return None
        common = common[: idx + 1]
    if len(common) < 8:
        return None
    return common


def _assert_safe_xml(raw_xml: bytes) -> None:
    """Reject DOCTYPE / ENTITY declarations across UTF-8/UTF-16/UTF-32 using Expat."""
    parser = expat.ParserCreate()

    def _forbid(*_args: object, **_kwargs: object) -> None:
        raise ValueError("XML DOCTYPE/ENTITY declarations are disallowed.")

    parser.StartDoctypeDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.UnparsedEntityDeclHandler = _forbid
    parser.NotationDeclHandler = _forbid
    parser.Parse(raw_xml, True)


def _next_same_origin(cur: str, resp: httpx.Response, origin_url: str) -> str | None:
    loc = resp.headers.get("location")
    if not loc:
        return None
    nxt = urljoin(cur, loc)
    if not is_safe_http_url(nxt) or not same_origin(nxt, origin_url):
        return None
    return nxt


async def _read_xml_capped(
    client: httpx.AsyncClient, url: str, notices: list[str] | None = None
) -> bytes | None:
    cur = url
    for _ in range(4):
        try:
            async with client.stream(
                "GET",
                cur,
                headers={"Accept-Encoding": "identity"},
                follow_redirects=False,
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    nxt = _next_same_origin(cur, resp, url)
                    if not nxt:
                        return None
                    cur = nxt
                    continue
                if resp.status_code != 200:
                    return None
                cenc = resp.headers.get("content-encoding", "").strip().lower()
                if cenc and cenc != "identity":
                    return None
                buf = bytearray()
                byte_iter = (
                    resp.aiter_bytes(chunk_size=65536)
                    if resp.is_stream_consumed
                    else resp.aiter_raw(chunk_size=65536)
                )
                async for chunk in byte_iter:
                    buf.extend(chunk)
                    if len(buf) > _MAX_CATALOG_BYTES:
                        if notices is not None:
                            msg = (
                                f"THREDDS catalog on {httpx.URL(url).host} exceeded "
                                f"{_MAX_CATALOG_BYTES} bytes. Unindexed files may be missing."
                            )
                            if msg not in notices:
                                notices.append(msg)
                        return None
                return bytes(buf)
        except Exception:
            return None
    return None


def _parse_pos_int_header(val: str | None) -> int | None:
    if not val:
        return None
    s = val.strip()
    if s.isdigit():
        num = int(s)
        return num if num > 0 else None
    return None


def _is_rejected_ctype(headers: httpx.Headers) -> bool:
    ctype = headers.get("content-type", "").strip().lower()
    return any(ctype.startswith(pfx) for pfx in _REJECTED_CONTENT_PREFIXES)


async def _head_no_xorigin(client: httpx.AsyncClient, url: str) -> httpx.Response | None:
    cur = url
    for _ in range(4):
        resp = await client.request("HEAD", cur, follow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308):
            nxt = _next_same_origin(cur, resp, url)
            if not nxt:
                return None
            cur = nxt
            continue
        return resp
    return None


async def _range_probe_no_xorigin(client: httpx.AsyncClient, url: str) -> tuple[bool, int | None]:
    cur = url
    for _ in range(4):
        async with client.stream(
            "GET", cur, headers={"Range": "bytes=0-0"}, follow_redirects=False
        ) as r2:
            if r2.status_code in (301, 302, 303, 307, 308):
                nxt = _next_same_origin(cur, r2, url)
                if not nxt:
                    return False, None
                cur = nxt
                continue
            if _is_rejected_ctype(r2.headers):
                return False, None
            if r2.status_code == 206:
                m = _CONTENT_RANGE_TOTAL_RE.match(r2.headers.get("content-range", "").strip())
                sz = int(m.group(1)) if m else None
                if sz == 0:
                    return False, None
                return True, sz
            if r2.status_code == 200:
                sz = _parse_pos_int_header(r2.headers.get("content-length"))
                if r2.headers.get("content-length") is not None and sz is None:
                    return False, None
                return True, sz
            return False, None
    return False, None


async def _probe_head_size(client: httpx.AsyncClient, url: str) -> tuple[bool, int | None]:
    """Probe HEAD (or Range fallback on 405/501) without cross-origin redirects."""
    try:
        resp = await _head_no_xorigin(client, url)
        if resp is None:
            return False, None
        if resp.status_code == 200:
            if _is_rejected_ctype(resp.headers):
                return False, None
            sz = _parse_pos_int_header(resp.headers.get("content-length"))
            if resp.headers.get("content-length") is not None and sz is None:
                return False, None
            return True, sz
        if resp.status_code in (404, 410, 403):
            return False, None
        if resp.status_code in (405, 501):
            return await _range_probe_no_xorigin(client, url)
    except Exception:
        return False, None
    return False, None


def _is_safe_catalog_relpath(url_path: str, expected_name: str) -> bool:
    if has_control_chars(url_path) or any(c.isspace() or c in "?#%\\" for c in url_path):
        return False
    posix = PurePosixPath(url_path)
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return False
    return parts[-1] == expected_name


def _is_safe_nc_filename(name: str) -> bool:
    return bool(
        name
        and name.endswith(".nc")
        and "/" not in name
        and "\\" not in name
        and ".." not in name
        and not has_control_chars(name)
        and not any(c.isspace() or c in "?#%" for c in name)
    )


def _make_probed_asset(fname: str, href: str, exact_size: int | None, source: str) -> FileAsset:
    yr_range = parse_filename_years(fname)
    return FileAsset(
        filename=fname,
        href=href,
        size_bytes=exact_size,
        sha256=None,
        node=urlparse(href).netloc,
        start_year=yr_range[0] if yr_range else None,
        end_year=yr_range[1] if yr_range else None,
        source=source,  # type: ignore[arg-type]
    )


async def probe_thredds_catalog(
    dataset: DatasetRecord,
    client: httpx.AsyncClient,
    *,
    max_head_probes: int = 20,
    notices: list[str] | None = None,
) -> list[FileAsset]:
    """Probe THREDDS catalog.xml siblings for unindexed .nc files with matching prefix."""
    prefix = _dataset_file_prefix(dataset.files)
    if not prefix:
        return []

    existing_names = {f.filename for f in dataset.files}
    catalog_targets: list[tuple[str, str, str]] = []
    seen_cats: set[str] = set()
    for f in dataset.files:
        for u in [f.href, *f.alternate_urls]:
            m = _THREDDS_FILESERVER_RE.match(u)
            if not m:
                continue
            origin, thredds_pfx, dir_path = m.groups()
            cat_url = f"{origin}{thredds_pfx}/catalog/{dir_path}/catalog.xml"
            if cat_url not in seen_cats:
                seen_cats.add(cat_url)
                catalog_targets.append((origin, thredds_pfx, cat_url))

    discovered: list[FileAsset] = []
    head_count = 0
    for origin, thredds_pfx, cat_url in catalog_targets:
        raw_xml = await _read_xml_capped(client, cat_url, notices)
        if not raw_xml:
            continue
        try:
            _assert_safe_xml(raw_xml)
            root = ET.fromstring(raw_xml)
        except (ValueError, ET.ParseError, expat.ExpatError):
            continue

        service_base = f"{thredds_pfx}/fileServer/"
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "service" and elem.attrib.get("serviceType") == "HTTPServer":
                base = elem.attrib.get("base")
                if (
                    base
                    and not has_control_chars(base)
                    and not any(c.isspace() or c in "?#%\\" for c in base)
                    and not any(p == ".." for p in PurePosixPath(base).parts)
                ):
                    service_base = base
                break

        for elem in root.iter():
            if head_count >= max_head_probes:
                break
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag != "dataset":
                continue
            url_path = elem.attrib.get("urlPath")
            name = elem.attrib.get("name") or (url_path.rsplit("/", 1)[-1] if url_path else "")
            if not url_path or not _is_safe_nc_filename(name):
                continue
            if name in existing_names or not name.startswith(prefix):
                continue
            if not _is_safe_catalog_relpath(url_path, name):
                continue

            file_url = urljoin(
                origin.rstrip("/") + "/",
                f"{service_base.strip('/')}/{url_path.lstrip('/')}",
            )
            if not is_safe_http_url(file_url) or not same_origin(file_url, cat_url):
                continue

            head_count += 1
            ok, exact_size = await _probe_head_size(client, file_url)
            if not ok:
                continue

            existing_names.add(name)
            discovered.append(_make_probed_asset(name, file_url, exact_size, "catalog_probe"))
    return discovered


def _to_index(year: int, rest: str) -> int | None:
    if rest == "":
        return year
    month = int(rest)
    if 1 <= month <= 12:
        return year * 12 + (month - 1)
    return None


def _format_span(s_idx: int, e_idx: int, kind: str) -> str:
    if kind == "Y":
        return f"{s_idx:04d}-{e_idx:04d}"
    sy, sm = divmod(s_idx, 12)
    ey, em = divmod(e_idx, 12)
    return f"{sy:04d}{sm + 1:02d}-{ey:04d}{em + 1:02d}"


async def probe_time_gaps(
    dataset: DatasetRecord,
    client: httpx.AsyncClient,
    *,
    max_guesses: int = 10,
) -> list[FileAsset]:
    """Guess & probe interior time-gap filenames when a dataset has >=2 span files."""
    groups: dict[tuple[str, str, str], list[tuple[int, int, FileAsset]]] = {}
    existing_names = {f.filename for f in dataset.files}

    for f in dataset.files:
        if not _is_safe_nc_filename(f.filename) or "/" not in f.href:
            continue
        parsed_href = urlparse(f.href)
        if parsed_href.query or parsed_href.fragment:
            continue
        m = _SPAN_RE.match(f.filename)
        if not m:
            continue
        s_rest, e_rest = m.group("s_rest"), m.group("e_rest")
        if len(s_rest) != len(e_rest):
            continue
        kind = "YM" if len(s_rest) == 2 else "Y"
        s_idx = _to_index(int(m.group("s_year")), s_rest)
        e_idx = _to_index(int(m.group("e_year")), e_rest)
        if s_idx is None or e_idx is None or s_idx > e_idx:
            continue
        parent_dir = f.href.rsplit("/", 1)[0]
        groups.setdefault((parent_dir, m.group("prefix"), kind), []).append((s_idx, e_idx, f))

    discovered: list[FileAsset] = []
    probes = 0
    for (parent_dir, prefix, kind), entries in groups.items():
        if len(entries) < 2 or probes >= max_guesses:
            continue
        sample_href = entries[0][2].href
        entries.sort(key=lambda t: (t[0], t[1]))
        durations = sorted(e - s + 1 for s, e, _ in entries)
        step = durations[len(durations) // 2]
        if step <= 0:
            continue

        max_end = entries[0][1]
        for idx in range(len(entries) - 1):
            next_start, next_end, _ = entries[idx + 1]
            if next_start <= max_end + 1:
                max_end = max(max_end, next_end)
                continue

            gap_start = max_end + 1
            gap_end = next_start - 1
            max_end = max(max_end, next_end)

            step_spans: list[tuple[int, int]] = []
            cur = gap_start
            while cur <= gap_end and len(step_spans) < max_guesses:
                c_end = min(cur + step - 1, gap_end)
                step_spans.append((cur, c_end))
                cur = c_end + 1

            step_hits = 0
            for cs, ce in step_spans:
                if probes >= max_guesses:
                    break
                fname = f"{prefix}{_format_span(cs, ce, kind)}.nc"
                if fname in existing_names or not _is_safe_nc_filename(fname):
                    continue
                cand_url = f"{parent_dir}/{fname}"
                if not is_safe_http_url(cand_url) or not same_origin(cand_url, sample_href):
                    continue
                probes += 1
                ok, exact_size = await _probe_head_size(client, cand_url)
                if ok:
                    step_hits += 1
                    existing_names.add(fname)
                    discovered.append(_make_probed_asset(fname, cand_url, exact_size, "guessed"))

            if step_hits == 0 and (gap_start, gap_end) not in step_spans and probes < max_guesses:
                fname = f"{prefix}{_format_span(gap_start, gap_end, kind)}.nc"
                cand_url = f"{parent_dir}/{fname}"
                if (
                    fname not in existing_names
                    and _is_safe_nc_filename(fname)
                    and is_safe_http_url(cand_url)
                    and same_origin(cand_url, sample_href)
                ):
                    probes += 1
                    ok, exact_size = await _probe_head_size(client, cand_url)
                    if ok:
                        existing_names.add(fname)
                        discovered.append(
                            _make_probed_asset(fname, cand_url, exact_size, "guessed")
                        )
    return discovered


async def probe_dataset_missing(
    dataset: DatasetRecord,
    client: httpx.AsyncClient,
    notices: list[str] | None = None,
) -> tuple[DatasetRecord, int, int]:
    """Run catalog.xml probing first, then bounded interior time-gap probing."""
    cat_assets = await probe_thredds_catalog(dataset, client, notices=notices)
    updated_files = [*dataset.files, *cat_assets]
    intermediate = dataset.model_copy(update={"files": updated_files})
    gap_assets = await probe_time_gaps(intermediate, client)
    if not cat_assets and not gap_assets:
        return dataset, 0, 0
    all_files = [*updated_files, *gap_assets]
    total_sz = (
        sum(f.size_bytes or 0 for f in all_files)
        if all(f.size_bytes is not None for f in all_files)
        else None
    )
    return (
        dataset.model_copy(update={"files": all_files, "total_size_bytes": total_sz}),
        len(cat_assets),
        len(gap_assets),
    )
