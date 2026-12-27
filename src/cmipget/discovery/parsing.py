from __future__ import annotations

import math
import re
from functools import lru_cache
from typing import Any

from pydantic import BaseModel

from cmipget import models as m
from cmipget.core.paths import is_safe_nc_name
from cmipget.core.security import has_control_chars, is_safe_http_url
from cmipget.discovery.semantics import _FILENAME_YEARS_RE, file_overlaps_years

_SHARED_FILTER_ATTRS = ("source_id", "experiment_id", "variable_id", "frequency", "realm",
                        "variant_label", "grid_label", "activity_id", "institution_id")
_OCEAN_REALMS = {"ocean", "ocnBgchem", "seaIce"}
_ATMOS_REALMS = {"atmos", "land", "aerosol", "atmosChem", "landIce"}
_DT_YEAR_RE, _HEX64_RE = re.compile(r"^\s*(\d{4})\b"), re.compile(r"(?:1220)?([0-9a-f]{64})", re.A)
_FAST_URL_RE = re.compile(r"^https?://([A-Za-z0-9.-]+)/[^\x00-\x1f\x7f\s\\]*$")
_SAME = ("source_id", "experiment_id", "variable_id", "table_id", "frequency",
         "region", "variant_label", "grid_label", "institution_id", "pid")
_STR_PROPS = (*((k, k) for k in _SAME), ("branding_suffix", "variable_branding_suffix"),
              ("branded_name", "variable_branded_name"))
_PROJ_KEYS = {p: tuple((a, f"{p}:{k}") for a, k in _STR_PROPS) for p in ("cmip6", "cmip7")}
_PROJ_META = {p: (f"{p}:tracking_id", f"{p}:realm", f"{p}:activity_id") for p in ("cmip6", "cmip7")}
_FA_NEW = m.FileAsset.__new__
_BM_D, _BM_F = BaseModel.__dict__["__dict__"].__set__, BaseModel.__pydantic_fields_set__.__set__
_BM_E, _BM_P = BaseModel.__pydantic_extra__.__set__, BaseModel.__pydantic_private__.__set__

@lru_cache(maxsize=512)
def _safe_host(h: str) -> bool: return is_safe_http_url(f"https://{h}/")
def _valid_nonneg_int(v: Any) -> int | None:
    if type(v) is int:
        return v if v >= 0 else None
    ok = isinstance(v, (int, float)) and not isinstance(v, bool)
    return int(v) if ok and math.isfinite(v) and v >= 0 else None
def _is_valid_stac_item_id(s: str) -> bool:
    return bool(s and s not in (".", "..") and "/" not in s and "\\" not in s
                and not has_control_chars(s))
def _parse_dt_year(dt: str | None) -> int | None:
    return int(mt.group(1)) if dt and (mt := _DT_YEAR_RE.match(dt)) else None
def parse_multihash_sha256(ck: str | None) -> str | None:
    mt = (_HEX64_RE.fullmatch(ck) or _HEX64_RE.fullmatch(ck.strip().lower())) if ck else None
    return mt.group(1) if mt else None
def _as_list(v: Any) -> list[str]:
    return [str(x) for x in v if x is not None] if isinstance(v, list) else (
        [] if v is None else [str(v)]
    )
def _as_str(v: Any) -> str | None:
    if v is None or type(v) is str:
        return v
    return (str(v[0]) if v else None) if isinstance(v, list) else str(v)

def build_cql2_filter(query: m.Query, project: m.SingleProject) -> dict[str, Any] | None:
    extra = ([("variable_branding_suffix", query.branding_suffix), ("region", query.region)]
             if project == "cmip7" else [("table_id", query.table_id)])
    args = [{"op": "=" if len(v) == 1 else "in",
             "args": [{"property": f"{project}:{sf}"}, v[0] if len(v) == 1 else v]}
            for sf, v in [(a, getattr(query, a)) for a in _SHARED_FILTER_ATTRS] + extra if v]
    if query.latest:
        args.append({"op": "=", "args": [{"property": "latest"}, True]})
    if not query.retracted:
        args.append({"op": "=", "args": [{"property": "retracted"}, False]})
    return None if not args else (args[0] if len(args) == 1 else {"op": "and", "args": args})

def parse_stac_feature(
    feature: dict[str, Any], project: m.SingleProject, node_name: str
) -> m.DatasetRecord:
    props = p if isinstance(p := feature.get("properties"), dict) else {}
    tid_k, realm_k, act_k = _PROJ_META[project]
    files, globus_url, kerchunk_url = [], None, None
    if isinstance(assets := feature.get("assets"), dict):
        fa_cls, fa_new, fappend = m.FileAsset, _FA_NEW, files.append
        set_d, set_f, set_e, set_p = _BM_D, _BM_F, _BM_E, _BM_P
        m_url, s_host, m_yr, fromhex = (
            _FAST_URL_RE.match, _safe_host, _FILENAME_YEARS_RE.search, bytes.fromhex
        )
        ok_dir, ok_stem, slen = "", "", 0
        for key, asset in assets.items():
            if (type(asset) is not dict and not isinstance(asset, dict)) or type(key) is not str:
                continue
            aget, href = asset.get, asset.get("href")
            if "protocol" in asset or "type" in asset or key == "globus":
                proto = aget("protocol")
                if key == "globus" or proto == "globus":
                    if not has_control_chars(key) and is_safe_http_url(href):
                        globus_url = globus_url or href
                    continue
                if proto == "kerchunk" or aget("type") == "application/kerchunk":
                    if not has_control_chars(key) and is_safe_http_url(href):
                        kerchunk_url = kerchunk_url or href
                    continue
            if (slen and len(key) == slen + 16 and key.startswith(ok_stem) and key[-10] == "-"
                    and key.endswith(".nc") and key[-16:-10].isascii() and key[-16:-10].isdigit()
                    and key[-9:-3].isascii() and key[-9:-3].isdigit()):
                sy, ey = int(key[-16:-12]), int(key[-9:-5])
            elif is_safe_nc_name(key):
                if (u := key.rfind("_")) >= 0:
                    ok_stem, slen = key[: u + 1], u + 1
                ym = m_yr(key, max(0, len(key) - 39))
                sy, ey = (int(ym.group(1)), int(ym.group(2))) if ym else (None, None)
            else:
                continue
            if sy is not None and ey is not None and sy > ey:
                sy = ey = None
            if type(href) is not str:
                continue
            if not (ok_dir and href == ok_dir + key):
                if (um := m_url(href)) and s_host(um.group(1)):
                    if href.endswith("/" + key):
                        ok_dir = href[: -len(key)]
                elif not is_safe_http_url(href):
                    continue
            alt_map = aget("alternate")
            alts = (list(dict.fromkeys(
                ah for alt in alt_map.values() if isinstance(alt, dict)
                and is_safe_http_url(ah := alt.get("href")) and ah != href
            )) if alt_map is not None and isinstance(alt_map, dict) else [])
            sz, raw_ck, sha = aget("file:size"), aget("file:checksum"), None
            sz_v = sz if type(sz) is int and sz >= 0 else _valid_nonneg_int(sz)
            if type(raw_ck) is str:
                try:
                    n = len(raw_ck)
                    sha = (raw_ck[4:].lower() if n == 68 and raw_ck.startswith("1220")
                           and len(fromhex(raw_ck)) == 34 else raw_ck.lower()
                           if n == 64 and len(fromhex(raw_ck)) == 32
                           else parse_multihash_sha256(raw_ck))
                except ValueError:
                    sha = parse_multihash_sha256(raw_ck)
            elif raw_ck:
                sha = parse_multihash_sha256(_as_str(raw_ck))
            lp, tid, nd = aget("file:local_path"), aget(tid_k), aget("alternate:name")
            fa = fa_new(fa_cls)
            set_d(fa, {"filename": key, "href": href, "alternate_urls": alts, "size_bytes": sz_v,
                       "sha256": sha, "start_year": sy, "end_year": ey, "source": "stac",
                       "local_path": lp if lp is None or type(lp) is str else _as_str(lp),
                       "tracking_id": tid if tid is None or type(tid) is str else _as_str(tid),
                       "node": nd if nd is None or type(nd) is str else _as_str(nd)})
            set_f(fa, {"filename", "href", "alternate_urls", "size_bytes", "sha256",
                       "local_path", "tracking_id", "node", "start_year", "end_year", "source"})
            set_e(fa, None)
            set_p(fa, None)
            fappend(fa)
    pget = props.get
    return m.DatasetRecord.model_construct(
        id=str(feature.get("id", "")), project=project, realm=_as_list(pget(realm_k)),
        activity_id=_as_list(pget(act_k)), version=_as_str(pget("version")),
        start_datetime=_as_str(pget("start_datetime")), end_datetime=_as_str(pget("end_datetime")),
        total_size_bytes=_valid_nonneg_int(pget("size")), files=files, globus_url=globus_url,
        kerchunk_url=kerchunk_url, discovery_node=node_name,
        **{a: _as_str(pget(pk)) for a, pk in _PROJ_KEYS[project]},
    )

def _ds_dt_overlaps(rec: m.DatasetRecord, yr: tuple[int, int]) -> bool:
    sy, ey = _parse_dt_year(rec.start_datetime), _parse_dt_year(rec.end_datetime)
    return not (sy is not None and ey is not None and sy <= ey) or file_overlaps_years((sy, ey), yr)

def _apply_dataset_years_precheck(recs: list[m.DatasetRecord], yr: tuple[int, int] | None):
    return recs if yr is None else [r for r in recs if _ds_dt_overlaps(r, yr)]

def _apply_years_filter(recs: list[m.DatasetRecord], yr: tuple[int, int] | None):
    if yr is None:
        return recs
    out: list[m.DatasetRecord] = []
    for rec in recs:
        if not rec.files:
            if _ds_dt_overlaps(rec, yr):
                out.append(rec)
        elif kept := [f for f in rec.files if file_overlaps_years(
            (f.start_year, f.end_year) if f.start_year is not None and f.end_year is not None
            else None, yr
        )]:
            sz = (sum(f.size_bytes or 0 for f in kept)
                  if all(f.size_bytes is not None for f in kept) else None)
            out.append(rec.model_copy(update={"files": kept, "total_size_bytes": sz}))
    return out

def _merge_dataset_records(stac_recs: list[m.DatasetRecord], solr_recs: list[m.DatasetRecord]):
    def _fkey(d: m.DatasetRecord):
        v = (d.source_id, d.experiment_id, d.variant_label, d.table_id, d.variable_id,
             d.grid_label, d.version)
        return tuple(str(x) for x in v) if all(v) else None
    merged = list(stac_recs)
    by_id = {d.id: d for d in merged if d.id}
    by_key = {k: d for d in merged if (k := _fkey(d)) is not None}
    added_ds = merged_rep = 0
    for s_ds in solr_recs:
        k = _fkey(s_ds)
        if (target := by_id.get(s_ds.id) or (by_key.get(k) if k else None)) is None:
            merged.append(s_ds)
            if s_ds.id:
                by_id[s_ds.id] = s_ds
            if k is not None:
                by_key[k] = s_ds
            added_ds += 1
            continue
        fmap = {f.filename: f for f in target.files}
        for sf in s_ds.files:
            if (tf := fmap.get(sf.filename)) is None:
                target.files.append(sf)
                fmap[sf.filename] = sf
                continue
            if (tf.sha256 and sf.sha256 and tf.sha256.lower() != sf.sha256.lower()) or (
                tf.size_bytes is not None
                and sf.size_bytes is not None
                and tf.size_bytes != sf.size_bytes
            ):
                continue
            seen = {tf.href, *tf.alternate_urls}
            for u in (sf.href, *sf.alternate_urls):
                if u not in seen:
                    tf.alternate_urls.append(u)
                    seen.add(u)
                    merged_rep += 1
            tf.sha256, tf.tracking_id = tf.sha256 or sf.sha256, tf.tracking_id or sf.tracking_id
            tf.local_path = tf.local_path or sf.local_path
            tf.size_bytes = tf.size_bytes if tf.size_bytes is not None else sf.size_bytes
    return merged, added_ds, merged_rep
