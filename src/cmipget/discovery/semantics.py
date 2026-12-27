from __future__ import annotations

import difflib
import re
from collections import Counter

from cmipget import models as m

_FILENAME_YEARS_RE = re.compile(r"_(\d{4})(?:\d{2,10})?-(\d{4})(?:\d{2,10})?(?:-clim)?\.nc$")
_VARIANT_RE = re.compile(r"^r(\d+)i(\d+)(?:[a-z]+)?p(\d+)f(\d+)$")
_CMIP6_TO_CMIP7_EXP: dict[str, list[str]] = {
    k: v.split(",")
    for k, v in (
        x.split("=")
        for x in (
            "ssp119=scen7-vl,esm-scen7-vl ssp126=scen7-l,esm-scen7-l "
            "ssp245=scen7-m,esm-scen7-m,SSP2-com-CMIP7 ssp370=scen7-ml,esm-scen7-ml "
            "ssp434=scen7-ml,esm-scen7-ml ssp460=scen7-m,esm-scen7-m "
            "ssp534-over=scen7-hl,esm-scen7-hl ssp585=scen7-h,esm-scen7-h"
        ).split()
    )
}
_CMIP7_TO_CMIP6_EXP: dict[str, list[str]] = {
    "scen7-ln": ["ssp126"],
    "esm-scen7-ln": ["ssp126"],
    "esm-ssp2-com-cmip7": ["ssp245"],
}
for _c6, _c7s in _CMIP6_TO_CMIP7_EXP.items():
    for _c7 in _c7s:
        _CMIP7_TO_CMIP6_EXP.setdefault(_c7.lower(), [_c6])
_TABLE_TO_CMIP7_LOWER: dict[str, tuple[str, str | None]] = {
    k.lower(): (f, r or None)
    for item in (
        "Amon:mon:atmos Omon:mon:ocean Lmon:mon:land SImon:mon:seaIce LImon:mon:landIce "
        "AERmon:mon:aerosol CFmon:mon:atmos Emon:mon: day:day:atmos Oday:day:ocean "
        "SIday:day:seaIce Eday:day: 3hr:3hr:atmos 6hrLev:6hr:atmos 6hrPlev:6hr:atmos "
        "6hrPlevPt:6hr:atmos 1hr:1hr:atmos fx:fx: Ofx:fx:ocean Oyr:yr:ocean"
    ).split()
    for k, f, r in [item.split(":")]
}
_GLOSSARY_SPEC = (
    "variable_id;地表气温|近地面气温|气温|surface air temperature|near-surface air temperature|"
    "air temperature|sat|tas;tas;;"
    "variable_id;最高气温|日最高气温|tmax|tasmax|maximum temperature;tasmax;;"
    "variable_id;最低气温|日最低气温|tmin|tasmin|minimum temperature;tasmin;;"
    "variable_id;降水|降水量|降雨|precipitation|rainfall|precip|pr;pr;;"
    "variable_id;海表温度|海温|海面温度|sst|sea surface temperature|tos;tos;;"
    "variable_id;海表盐度|海面盐度|sss|sea surface salinity|sos;sos;;"
    "variable_id;海平面高度|海面高度|海表高度|ssh|sea surface height|zos;zos;;"
    "variable_id;海平面气压|slp|sea level pressure|psl;psl;;"
    "variable_id;表面气压|地表气压|surface pressure|ps;ps;;"
    "variable_id;位势高度|geopotential height|zg;zg;;"
    "variable_id;纬向风|东向风|u风|u wind|zonal wind|ua|uas;ua,uas;;"
    "variable_id;经向风|北向风|v风|v wind|meridional wind|va|vas;va,vas;;"
    "variable_id;比湿|specific humidity|huss|hus;huss,hus;;"
    "variable_id;相对湿度|relative humidity|hurs|hur;hurs,hur;;"
    "variable_id;海冰密集度|海冰覆盖度|sea ice concentration|sic|siconc;siconc;;"
    "experiment_id;历史|历史试验|historical;historical,esm-hist;;"
    "experiment_id;工业革命前|picontrol|pre-industrial;piControl,esm-piControl;;"
    "experiment_id;极低排放|very low emissions|ssp119|scen7-vl;scen7-vl,esm-scen7-vl;ssp119;"
    "experiment_id;低排放|low emissions|ssp126|scen7-l;scen7-l,esm-scen7-l;ssp126;"
    "experiment_id;中等排放|中排放|medium emissions|ssp245|scen7-m;"
    "scen7-m,esm-scen7-m,SSP2-com-CMIP7;ssp245;"
    "experiment_id;中高排放|medium-high emissions|ssp370|scen7-ml;scen7-ml,esm-scen7-ml;ssp370;"
    "experiment_id;高排放|high emissions|ssp585|scen7-h;scen7-h,esm-scen7-h;ssp585;"
    "frequency;月均|月平均|逐月|monthly|mon;mon;;frequency;日均|日平均|逐日|daily|day;day;;"
    "frequency;年均|年平均|逐年|annual|yearly|yr;yr;;"
    "frequency;逐小时|小时|hourly|3hr|6hr|1hr;1hr,3hr,6hr;;"
    "realm;大气|atmosphere|atmos;atmos;;realm;海洋|ocean;ocean;;"
    "realm;陆面|陆地|land;land;;realm;海冰|sea ice|seaice;seaIce;"
)
_GPARTS = _GLOSSARY_SPEC.split(";")
_GLOSSARY = tuple(
    (
        tuple(_GPARTS[i + 1].split("|")),
        _GPARTS[i],
        _GPARTS[i + 2].split(","),
        (_GPARTS[i + 3] or _GPARTS[i + 2]).split(","),
    )
    for i in range(0, len(_GPARTS), 4)
)
_VOCAB_FIELDS = (
    "source_id",
    "experiment_id",
    "variable_id",
    "frequency",
    "realm",
    "grid_label",
    "activity_id",
    "institution_id",
)
_SUMMARY_HINT_FIELDS = (*_VOCAB_FIELDS, "table_id", "branding_suffix", "region")
_RESOLVE_ORDER = (
    ("variable_id", "variable_id"),
    ("experiment_id", "experiment_id"),
    ("source_id", "source_id"),
    ("frequency", "frequency"),
    ("realm", "realm"),
    ("table_id", "table_id"),
    ("branding_suffix", "variable_branding_suffix"),
)


def _fuzzy_match(val: str, vocab: list[str], *, cutoff: float, min_sub: int = 1) -> list[str]:
    return difflib.get_close_matches(val, vocab, n=5, cutoff=cutoff) or (
        [c for c in vocab if val.lower() in c.lower()][:5] if len(val) >= min_sub else []
    )


def _hint(f: str, v: str, msg: str, sf: str | None = None, sv: list[str] | None = None):
    return m.SemanticHint(
        field=f, value=v, message=msg, suggested_field=sf, suggested_values=sv or []
    )


def parse_filename_years(fn: str) -> tuple[int, int] | None:
    if not (mt := _FILENAME_YEARS_RE.search(fn[-40:] if len(fn) > 40 else fn)):
        return None
    s, e = int(mt.group(1)), int(mt.group(2))
    return (s, e) if s <= e else None


def file_overlaps_years(fr: tuple[int, int] | None, qr: tuple[int, int] | None) -> bool:
    return (
        True
        if qr is None or fr is None
        else (fr[0] <= fr[1] and qr[0] <= qr[1] and fr[0] <= qr[1] and qr[0] <= fr[1])
    )


def needs_semantic_summaries(query: m.Query) -> bool:
    return any(getattr(query, field) for field in _SUMMARY_HINT_FIELDS)


def collect_semantic_hints(
    query: m.Query, project: m.SingleProject, summaries: dict[str, list[str]] | None = None
) -> list[m.SemanticHint]:
    exp_map = _CMIP6_TO_CMIP7_EXP if project == "cmip7" else _CMIP7_TO_CMIP6_EXP
    hints = [
        _hint("experiment_id", e, f"'{e}' maps to {s} in {project}.", "experiment_id", s)
        for e in query.experiment_id
        if (s := exp_map.get(e.lower()))
    ]
    if project == "cmip7":
        for tbl in query.table_id:
            if mapped := _TABLE_TO_CMIP7_LOWER.get(tbl.lower()):
                freq, realm = mapped
                hints.append(
                    _hint("table_id", tbl, f"Use frequency='{freq}'.", "frequency", [freq])
                )
                if realm:
                    hints.append(_hint("table_id", tbl, f"Use realm='{realm}'.", "realm", [realm]))
            else:
                hints.append(_hint("table_id", tbl, "CMIP7 does not use table_id.", "frequency"))
    else:
        hints.extend(
            _hint("branding_suffix", b, "CMIP7-only; use table_id.", "table_id")
            for b in query.branding_suffix
        )
        hints.extend(_hint("region", r, "CMIP7-only.") for r in query.region)
    if summaries:
        hinted = {(h.field, h.value) for h in hints}
        extra = (
            [
                ("branding_suffix", "variable_branding_suffix", query.branding_suffix),
                ("region", "region", query.region),
            ]
            if project == "cmip7"
            else [("table_id", "table_id", query.table_id)]
        )
        for qf, sk, vals in [(f, f, getattr(query, f)) for f in _VOCAB_FIELDS] + extra:
            if allowed := summaries.get(sk):
                allowed_s = set(allowed)
                for val in vals:
                    if val not in allowed_s and (qf, val) not in hinted:
                        close = _fuzzy_match(val, allowed, cutoff=0.5)
                        sfx = f" Did you mean: {', '.join(close)}?" if close else ""
                        hints.append(
                            _hint(qf, val, f"'{val}' not in {project} {qf}.{sfx}", qf, close)
                        )
    return hints


def resolve_natural_terms(
    terms: list[str],
    project: m.SingleProject = "cmip7",
    summaries: dict[str, list[str]] | None = None,
) -> list[m.ResolvedTerm]:
    results: list[m.ResolvedTerm] = []
    for raw in terms:
        if not (term := raw.strip()):
            continue
        low = term.lower()
        matched = next(((f, c7, c6) for al, f, c7, c6 in _GLOSSARY if low in al), None)
        if matched is None:
            hit = max(
                (
                    (len(a), (f, c7, c6))
                    for al, f, c7, c6 in _GLOSSARY
                    for a in al
                    if len(a) >= 2 and not a.isascii() and a in low
                ),
                default=None,
                key=lambda x: x[0],
            )
            matched = hit[1] if hit else None
        if matched is not None:
            field, c7, c6 = matched
            cands = c7 if project == "cmip7" else c6
            if summaries and (avail := summaries.get(field)):
                cands = [v for v in cands if v in set(avail)] or cands
            results.append(
                m.ResolvedTerm(input_term=term, field=field, matches=cands, source="glossary")
            )
            continue
        bf, bm = "unknown", []
        if summaries:
            for out_f, sk in _RESOLVE_ORDER:
                if vocab := summaries.get(sk):
                    if exact := [v for v in vocab if v.lower() == low]:
                        bf, bm = out_f, exact
                        break
                    if not bm and (close := _fuzzy_match(term, vocab, cutoff=0.6, min_sub=3)):
                        bf, bm = out_f, close
        results.append(
            m.ResolvedTerm(
                input_term=term, field=bf, matches=bm, source="vocabulary" if bm else "unmatched"
            )
        )
    return results


def _variant_sort_key(variant: str | None) -> tuple[int, tuple[int, ...], str]:
    if variant == "r1i1p1f1":
        return (0, (1, 1, 1, 1), variant)
    if variant and (mt := _VARIANT_RE.match(variant)):
        return (1, tuple(int(g) for g in mt.groups()), variant)
    return (2, (), variant or "")


def select_one_member(
    datasets: list[m.DatasetRecord], *, by_model_group: bool = False
) -> list[m.DatasetRecord]:
    vkey = _variant_sort_key
    if by_model_group:
        best_v: dict[tuple[object, ...], str | None] = {}
        for ds in datasets:
            mk = (ds.project, ds.source_id)
            if mk not in best_v or vkey(ds.variant_label) < vkey(best_v[mk]):
                best_v[mk] = ds.variant_label
        return [ds for ds in datasets if ds.variant_label == best_v.get((ds.project, ds.source_id))]
    best: dict[tuple[object, ...], m.DatasetRecord] = {}
    for ds in datasets:
        k = (
            ds.project,
            ds.source_id,
            ds.experiment_id,
            ds.variable_id,
            ds.branding_suffix or ds.table_id,
            ds.frequency,
            ds.grid_label,
            ds.region,
        )
        if (prev := best.get(k)) is None or vkey(ds.variant_label) < vkey(prev.variant_label):
            best[k] = ds
    return list(best.values())


def limit_complete_groups(
    datasets: list[m.DatasetRecord], limit: int
) -> tuple[list[m.DatasetRecord], list[str]]:
    if len(datasets) <= limit:
        return datasets, []
    groups: dict[tuple[object, ...], list[m.DatasetRecord]] = {}
    for ds in datasets:
        groups.setdefault((ds.project, ds.source_id, ds.variant_label), []).append(ds)
    kept, dropped = [], 0
    for grp in groups.values():
        if not kept or len(kept) + len(grp) <= limit:
            kept.extend(grp)
        else:
            dropped += 1
    return (
        kept,
        [f"Aligned --limit={limit} to complete groups (kept {len(kept)}, omitted {dropped})."]
        if dropped or len(kept) > limit
        else [],
    )


def analyze_ambiguities(
    query: m.Query, datasets: list[m.DatasetRecord]
) -> list[m.AmbiguityWarning]:
    if not datasets:
        return []
    checks = (
        (
            "variant_label",
            query.variant_label or query.one_member,
            [d.variant_label for d in datasets],
            "Pass --one-member (or -rlzn r1i1p1f1).",
        ),
        (
            "branding_suffix",
            query.branding_suffix,
            [d.branding_suffix for d in datasets if d.project == "cmip7"],
            "Pass -b / --branding.",
        ),
        (
            "table_id",
            query.table_id,
            [d.table_id for d in datasets if d.project == "cmip6"],
            "Pass -t / --table <table> (e.g. Amon).",
        ),
        ("grid_label", query.grid_label, [d.grid_label for d in datasets], "Pass --grid <label>."),
        (
            "region",
            query.region,
            [d.region for d in datasets if d.project == "cmip7"],
            "Pass --region <region> (e.g. glb).",
        ),
    )
    return [
        m.AmbiguityWarning(
            field=f,
            distinct_count=len(c),
            top_values=[k for k, _ in c.most_common(6)],
            suggestion=sugg,
        )
        for f, constrained, vals, sugg in checks
        if not constrained and len(c := Counter(v for v in vals if v)) > 1
    ]


def filter_complete_series(
    query: m.Query, datasets: list[m.DatasetRecord]
) -> tuple[list[m.DatasetRecord], list[str]]:
    if not datasets:
        return [], []
    exps, vars_ = sorted(set(query.experiment_id)), sorted(set(query.variable_id))
    req = (
        {(e, v) for e in exps for v in vars_}
        if exps and vars_
        else {(e, None) for e in exps}
        if len(exps) > 1
        else {(None, v) for v in vars_}
        if len(vars_) > 1
        else set()
    )
    if len(req) <= 1:
        return datasets, []
    groups: dict[tuple[object, ...], list[m.DatasetRecord]] = {}
    anc: list[m.DatasetRecord] = []
    for ds in datasets:
        if vars_ and ds.variable_id not in vars_:
            anc.append(ds)
        else:
            key = (
                ds.project,
                ds.source_id,
                ds.variant_label,
                ds.grid_label,
                ds.frequency,
                ds.branding_suffix or ds.table_id,
                ds.region,
            )
            groups.setdefault(key, []).append(ds)
    kept, dropped_ex, dropped = [], [], 0
    for (_, src, var, *_rest), grp in groups.items():
        cov = {(d.experiment_id if exps else None, d.variable_id if vars_ else None) for d in grp}
        if missing := sorted(f"{e or '*'} / {v or '*'}" for e, v in req if (e, v) not in cov):
            dropped += 1
            if len(dropped_ex) < 4:
                dropped_ex.append(f"{src} ({var or '?'}): missing {', '.join(missing[:2])}")
        else:
            kept.extend(grp)
    return (
        [*kept, *anc],
        []
        if not dropped
        else [
            f"Filtered out {dropped} incomplete series under --complete ({'; '.join(dropped_ex)})."
        ],
    )
