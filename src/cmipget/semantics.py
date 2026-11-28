from __future__ import annotations

import difflib
import re
from collections import Counter

from cmipget.models import (
    AmbiguityWarning,
    DatasetRecord,
    Query,
    ResolvedTerm,
    SemanticHint,
    SingleProject,
)

_FILENAME_YEARS_RE = re.compile(r"_(\d{4})(?:\d{2,10})?-(\d{4})(?:\d{2,10})?(?:-clim)?\.nc$")
_VARIANT_RE = re.compile(r"^r(\d+)i(\d+)(?:[a-z]+)?p(\d+)f(\d+)$")

_CMIP6_TO_CMIP7_EXP: dict[str, list[str]] = {
    "ssp119": ["scen7-vl", "esm-scen7-vl"],
    "ssp126": ["scen7-l", "esm-scen7-l"],
    "ssp245": ["scen7-m", "esm-scen7-m", "SSP2-com-CMIP7"],
    "ssp370": ["scen7-ml", "esm-scen7-ml"],
    "ssp434": ["scen7-ml", "esm-scen7-ml"],
    "ssp460": ["scen7-m", "esm-scen7-m"],
    "ssp534-over": ["scen7-hl", "esm-scen7-hl"],
    "ssp585": ["scen7-h", "esm-scen7-h"],
}

_CMIP7_TO_CMIP6_EXP: dict[str, list[str]] = {
    "scen7-vl": ["ssp119"],
    "esm-scen7-vl": ["ssp119"],
    "scen7-l": ["ssp126"],
    "esm-scen7-l": ["ssp126"],
    "scen7-ln": ["ssp126"],
    "esm-scen7-ln": ["ssp126"],
    "scen7-m": ["ssp245"],
    "esm-scen7-m": ["ssp245"],
    "ssp2-com-cmip7": ["ssp245"],
    "esm-ssp2-com-cmip7": ["ssp245"],
    "scen7-ml": ["ssp370"],
    "esm-scen7-ml": ["ssp370"],
    "scen7-hl": ["ssp534-over"],
    "esm-scen7-hl": ["ssp534-over"],
    "scen7-h": ["ssp585"],
    "esm-scen7-h": ["ssp585"],
}

_TABLE_TO_CMIP7: dict[str, tuple[str, str | None]] = {
    "Amon": ("mon", "atmos"),
    "Omon": ("mon", "ocean"),
    "Lmon": ("mon", "land"),
    "SImon": ("mon", "seaIce"),
    "LImon": ("mon", "landIce"),
    "AERmon": ("mon", "aerosol"),
    "CFmon": ("mon", "atmos"),
    "Emon": ("mon", None),
    "day": ("day", "atmos"),
    "Oday": ("day", "ocean"),
    "SIday": ("day", "seaIce"),
    "Eday": ("day", None),
    "3hr": ("3hr", "atmos"),
    "6hrLev": ("6hr", "atmos"),
    "6hrPlev": ("6hr", "atmos"),
    "6hrPlevPt": ("6hr", "atmos"),
    "1hr": ("1hr", "atmos"),
    "fx": ("fx", None),
    "Ofx": ("fx", "ocean"),
    "Oyr": ("yr", "ocean"),
}
_TABLE_TO_CMIP7_LOWER: dict[str, tuple[str, str | None]] = {
    k.lower(): v for k, v in _TABLE_TO_CMIP7.items()
}

# Bilingual climate glossary: (aliases, field, cmip7_candidates, cmip6_candidates)
_GLOSSARY: list[tuple[tuple[str, ...], str, list[str], list[str]]] = [
    (
        (
            "地表气温",
            "近地面气温",
            "气温",
            "surface air temperature",
            "near-surface air temperature",
            "air temperature",
            "sat",
            "tas",
        ),
        "variable_id",
        ["tas"],
        ["tas"],
    ),
    (
        ("最高气温", "日最高气温", "tmax", "tasmax", "maximum temperature"),
        "variable_id",
        ["tasmax"],
        ["tasmax"],
    ),
    (
        ("最低气温", "日最低气温", "tmin", "tasmin", "minimum temperature"),
        "variable_id",
        ["tasmin"],
        ["tasmin"],
    ),
    (
        ("降水", "降水量", "降雨", "precipitation", "rainfall", "precip", "pr"),
        "variable_id",
        ["pr"],
        ["pr"],
    ),
    (
        ("海表温度", "海温", "海面温度", "sst", "sea surface temperature", "tos"),
        "variable_id",
        ["tos"],
        ["tos"],
    ),
    (
        ("海表盐度", "海面盐度", "sss", "sea surface salinity", "sos"),
        "variable_id",
        ["sos"],
        ["sos"],
    ),
    (
        ("海平面高度", "海面高度", "海表高度", "ssh", "sea surface height", "zos"),
        "variable_id",
        ["zos"],
        ["zos"],
    ),
    (
        ("海平面气压", "slp", "sea level pressure", "psl"),
        "variable_id",
        ["psl"],
        ["psl"],
    ),
    (("表面气压", "地表气压", "surface pressure", "ps"), "variable_id", ["ps"], ["ps"]),
    (("位势高度", "geopotential height", "zg"), "variable_id", ["zg"], ["zg"]),
    (
        ("纬向风", "东向风", "u风", "u wind", "zonal wind", "ua", "uas"),
        "variable_id",
        ["ua", "uas"],
        ["ua", "uas"],
    ),
    (
        ("经向风", "北向风", "v风", "v wind", "meridional wind", "va", "vas"),
        "variable_id",
        ["va", "vas"],
        ["va", "vas"],
    ),
    (("比湿", "specific humidity", "huss", "hus"), "variable_id", ["huss", "hus"], ["huss", "hus"]),
    (
        ("相对湿度", "relative humidity", "hurs", "hur"),
        "variable_id",
        ["hurs", "hur"],
        ["hurs", "hur"],
    ),
    (
        ("海冰密集度", "海冰覆盖度", "sea ice concentration", "sic", "siconc"),
        "variable_id",
        ["siconc"],
        ["siconc"],
    ),
    (
        ("历史", "历史试验", "historical"),
        "experiment_id",
        ["historical", "esm-hist"],
        ["historical", "esm-hist"],
    ),
    (
        ("工业革命前", "picontrol", "pre-industrial"),
        "experiment_id",
        ["piControl", "esm-piControl"],
        ["piControl", "esm-piControl"],
    ),
    (
        ("极低排放", "very low emissions", "ssp119", "scen7-vl"),
        "experiment_id",
        ["scen7-vl", "esm-scen7-vl"],
        ["ssp119"],
    ),
    (
        ("低排放", "low emissions", "ssp126", "scen7-l"),
        "experiment_id",
        ["scen7-l", "esm-scen7-l"],
        ["ssp126"],
    ),
    (
        ("中等排放", "中排放", "medium emissions", "ssp245", "scen7-m"),
        "experiment_id",
        ["scen7-m", "esm-scen7-m", "SSP2-com-CMIP7"],
        ["ssp245"],
    ),
    (
        ("中高排放", "medium-high emissions", "ssp370", "scen7-ml"),
        "experiment_id",
        ["scen7-ml", "esm-scen7-ml"],
        ["ssp370"],
    ),
    (
        ("高排放", "high emissions", "ssp585", "scen7-h"),
        "experiment_id",
        ["scen7-h", "esm-scen7-h"],
        ["ssp585"],
    ),
    (("月均", "月平均", "逐月", "monthly", "mon"), "frequency", ["mon"], ["mon"]),
    (("日均", "日平均", "逐日", "daily", "day"), "frequency", ["day"], ["day"]),
    (("年均", "年平均", "逐年", "annual", "yearly", "yr"), "frequency", ["yr"], ["yr"]),
    (
        ("逐小时", "小时", "hourly", "3hr", "6hr", "1hr"),
        "frequency",
        ["1hr", "3hr", "6hr"],
        ["1hr", "3hr", "6hr"],
    ),
    (("大气", "atmosphere", "atmos"), "realm", ["atmos"], ["atmos"]),
    (("海洋", "ocean"), "realm", ["ocean"], ["ocean"]),
    (("陆面", "陆地", "land"), "realm", ["land"], ["land"]),
    (("海冰", "sea ice", "seaice"), "realm", ["seaIce"], ["seaIce"]),
]


def parse_filename_years(filename: str) -> tuple[int, int] | None:
    """Extract (start_year, end_year) from a standard CMIP NetCDF filename."""
    m = _FILENAME_YEARS_RE.search(filename)
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    return (start, end) if start <= end else None


def file_overlaps_years(
    file_range: tuple[int, int] | None,
    query_range: tuple[int, int] | None,
) -> bool:
    """Return True if a file's time span overlaps query_range (or if either is unconstrained)."""
    if query_range is None or file_range is None:
        return True
    return file_range[0] <= query_range[1] and file_range[1] >= query_range[0]


def collect_semantic_hints(
    query: Query,
    project: SingleProject,
    summaries: dict[str, list[str]] | None = None,
) -> list[SemanticHint]:
    """Generate non-silent cross-generation hints and fuzzy spelling suggestions."""
    hints: list[SemanticHint] = []

    if project == "cmip7":
        for exp in query.experiment_id:
            sugg = _CMIP6_TO_CMIP7_EXP.get(exp.lower())
            if sugg:
                hints.append(
                    SemanticHint(
                        field="experiment_id",
                        value=exp,
                        message=(
                            f"'{exp}' is a CMIP6 ScenarioMIP ID; "
                            "CMIP7 uses scen7-* / esm-scen7-* IDs."
                        ),
                        suggested_field="experiment_id",
                        suggested_values=sugg,
                    )
                )
        for tbl in query.table_id:
            mapped = _TABLE_TO_CMIP7_LOWER.get(tbl.lower())
            if mapped:
                freq, realm = mapped
                msg = f"CMIP7 removed table_id='{tbl}'. Use frequency='{freq}'"
                if realm:
                    msg += f" and realm='{realm}'"
                msg += "."
                hints.append(
                    SemanticHint(
                        field="table_id",
                        value=tbl,
                        message=msg,
                        suggested_field="frequency",
                        suggested_values=[freq],
                    )
                )
                if realm:
                    hints.append(
                        SemanticHint(
                            field="table_id",
                            value=tbl,
                            message=f"For table_id='{tbl}', set CMIP7 realm='{realm}'.",
                            suggested_field="realm",
                            suggested_values=[realm],
                        )
                    )
            else:
                hints.append(
                    SemanticHint(
                        field="table_id",
                        value=tbl,
                        message=(
                            "CMIP7 does not use table_id; filter by frequency, realm, "
                            "and branding_suffix instead."
                        ),
                        suggested_field="frequency",
                    )
                )

    if project == "cmip6":
        for exp in query.experiment_id:
            sugg = _CMIP7_TO_CMIP6_EXP.get(exp.lower())
            if sugg:
                hints.append(
                    SemanticHint(
                        field="experiment_id",
                        value=exp,
                        message=f"'{exp}' is a CMIP7 scenario ID; CMIP6 equivalent is {sugg}.",
                        suggested_field="experiment_id",
                        suggested_values=sugg,
                    )
                )
        for bs in query.branding_suffix:
            hints.append(
                SemanticHint(
                    field="branding_suffix",
                    value=bs,
                    message="branding_suffix is CMIP7-only; use table_id and frequency in CMIP6.",
                    suggested_field="table_id",
                )
            )
        for reg in query.region:
            hints.append(
                SemanticHint(
                    field="region",
                    value=reg,
                    message="region is CMIP7-only and not present in CMIP6 STAC metadata.",
                )
            )

    if summaries:
        hinted_keys = {(h.field, h.value) for h in hints}
        vocab_checks: list[tuple[str, str, list[str]]] = [
            ("source_id", "source_id", query.source_id),
            ("experiment_id", "experiment_id", query.experiment_id),
            ("variable_id", "variable_id", query.variable_id),
            ("frequency", "frequency", query.frequency),
            ("realm", "realm", query.realm),
            ("grid_label", "grid_label", query.grid_label),
            ("activity_id", "activity_id", query.activity_id),
            ("institution_id", "institution_id", query.institution_id),
        ]
        if project == "cmip7":
            vocab_checks.extend(
                [
                    ("branding_suffix", "variable_branding_suffix", query.branding_suffix),
                    ("region", "region", query.region),
                ]
            )
        else:
            vocab_checks.append(("table_id", "table_id", query.table_id))

        for query_field, summary_key, values in vocab_checks:
            allowed = summaries.get(summary_key)
            if not allowed:
                continue
            allowed_set = set(allowed)
            for val in values:
                if val in allowed_set or (query_field, val) in hinted_keys:
                    continue
                close = difflib.get_close_matches(val, allowed, n=5, cutoff=0.5)
                if not close:
                    low = val.lower()
                    close = [cand for cand in allowed if low in cand.lower()][:5]
                if close:
                    hints.append(
                        SemanticHint(
                            field=query_field,
                            value=val,
                            message=(
                                f"'{val}' was not found in {project} {query_field} vocabulary. "
                                f"Did you mean: {', '.join(close)}?"
                            ),
                            suggested_field=query_field,
                            suggested_values=close,
                        )
                    )
                else:
                    hints.append(
                        SemanticHint(
                            field=query_field,
                            value=val,
                            message=(
                                f"'{val}' was not found in {project} {query_field} vocabulary."
                            ),
                            suggested_field=query_field,
                        )
                    )

    return hints


def resolve_natural_terms(
    terms: list[str],
    project: SingleProject = "cmip7",
    summaries: dict[str, list[str]] | None = None,
) -> list[ResolvedTerm]:
    """Map CN/EN climate terms or misspellings to canonical CMIP6/CMIP7 facet values."""
    results: list[ResolvedTerm] = []
    for raw in terms:
        term = raw.strip()
        if not term:
            continue
        low = term.lower()
        matched_entry: tuple[str, list[str], list[str]] | None = None
        for aliases, field, c7_vals, c6_vals in _GLOSSARY:
            if any(low == a for a in aliases):
                matched_entry = (field, c7_vals, c6_vals)
                break
        if matched_entry is None:
            best_len = 0
            for aliases, field, c7_vals, c6_vals in _GLOSSARY:
                for a in aliases:
                    if len(a) >= 2 and not a.isascii() and a in low and len(a) > best_len:
                        best_len = len(a)
                        matched_entry = (field, c7_vals, c6_vals)

        if matched_entry is not None:
            field, c7_vals, c6_vals = matched_entry
            cands = c7_vals if project == "cmip7" else c6_vals
            if summaries and summaries.get(field):
                avail = set(summaries[field])
                filtered = [v for v in cands if v in avail]
                if filtered:
                    cands = filtered
            results.append(
                ResolvedTerm(input_term=term, field=field, matches=cands, source="glossary")
            )
            continue

        if summaries:
            best_field = "unknown"
            best_matches: list[str] = []
            search_order = [
                ("variable_id", "variable_id"),
                ("experiment_id", "experiment_id"),
                ("source_id", "source_id"),
                ("frequency", "frequency"),
                ("realm", "realm"),
                ("table_id", "table_id"),
                ("branding_suffix", "variable_branding_suffix"),
            ]
            for out_field, sum_key in search_order:
                vocab = summaries.get(sum_key, [])
                if not vocab:
                    continue
                exact = [v for v in vocab if v.lower() == low]
                if exact:
                    best_field, best_matches = out_field, exact
                    break
                close = difflib.get_close_matches(term, vocab, n=5, cutoff=0.6)
                if not close and len(low) >= 3:
                    close = [v for v in vocab if low in v.lower()][:5]
                if close and not best_matches:
                    best_field, best_matches = out_field, close
            results.append(
                ResolvedTerm(
                    input_term=term,
                    field=best_field,
                    matches=best_matches,
                    source="vocabulary" if best_matches else "unmatched",
                )
            )
        else:
            results.append(
                ResolvedTerm(input_term=term, field="unknown", matches=[], source="unmatched")
            )
    return results


def _variant_sort_key(variant: str | None) -> tuple[int, tuple[int, ...], str]:
    if variant == "r1i1p1f1":
        return (0, (1, 1, 1, 1), variant)
    if variant:
        m = _VARIANT_RE.match(variant)
        if m:
            return (1, tuple(int(g) for g in m.groups()), variant)
    return (2, (), variant or "")


def select_one_member(
    datasets: list[DatasetRecord],
    *,
    by_model_group: bool = False,
) -> list[DatasetRecord]:
    """Keep one representative ensemble member (preferring r1i1p1f1) per series or model."""
    if by_model_group:
        best_variant: dict[tuple[object, ...], str | None] = {}
        for ds in datasets:
            mkey = (ds.project, ds.source_id)
            if mkey not in best_variant or (
                _variant_sort_key(ds.variant_label) < _variant_sort_key(best_variant[mkey])
            ):
                best_variant[mkey] = ds.variant_label
        return [
            ds
            for ds in datasets
            if ds.variant_label == best_variant.get((ds.project, ds.source_id))
        ]

    best: dict[tuple[object, ...], DatasetRecord] = {}
    for ds in datasets:
        key = (
            ds.project,
            ds.source_id,
            ds.experiment_id,
            ds.variable_id,
            ds.branding_suffix or ds.table_id,
            ds.frequency,
            ds.grid_label,
            ds.region,
        )
        prev = best.get(key)
        if prev is None or (
            _variant_sort_key(ds.variant_label) < _variant_sort_key(prev.variant_label)
        ):
            best[key] = ds
    return list(best.values())


def limit_complete_groups(
    datasets: list[DatasetRecord],
    limit: int,
) -> tuple[list[DatasetRecord], list[str]]:
    """Truncate datasets at (project, model, variant) boundaries to preserve completeness."""
    if len(datasets) <= limit:
        return datasets, []
    groups: dict[tuple[object, ...], list[DatasetRecord]] = {}
    for ds in datasets:
        groups.setdefault((ds.project, ds.source_id, ds.variant_label), []).append(ds)
    kept: list[DatasetRecord] = []
    dropped_groups = 0
    for grp in groups.values():
        if not kept or len(kept) + len(grp) <= limit:
            kept.extend(grp)
        else:
            dropped_groups += 1
    notices: list[str] = []
    if dropped_groups > 0 or len(kept) > limit:
        notices.append(
            f"Aligned --limit={limit} to complete (model, variant) group boundaries "
            f"(kept {len(kept)} dataset(s), omitted {dropped_groups} trailing group(s))."
        )
    return kept, notices


def analyze_ambiguities(query: Query, datasets: list[DatasetRecord]) -> list[AmbiguityWarning]:
    """Detect unconstrained facets that returned multiple variants/grids/brandings."""
    if not datasets:
        return []
    checks: list[tuple[str, list[str], list[str | None], str]] = [
        (
            "variant_label",
            query.variant_label or (["__one_member__"] if query.one_member else []),
            [d.variant_label for d in datasets],
            "Pass --one-member (or -rlzn r1i1p1f1) to keep one representative member per model.",
        ),
        (
            "branding_suffix",
            query.branding_suffix,
            [d.branding_suffix for d in datasets if d.project == "cmip7"],
            "Pass -b / --branding <suffix> (e.g. tavg-h2m-hxy-u) to choose one CMIP7 form.",
        ),
        (
            "table_id",
            query.table_id,
            [d.table_id for d in datasets if d.project == "cmip6"],
            "Pass -t / --table <table> (e.g. Amon) to choose one CMIP6 CMOR table.",
        ),
        (
            "grid_label",
            query.grid_label,
            [d.grid_label for d in datasets],
            "Pass --grid <label> to select a single spatial grid.",
        ),
        (
            "region",
            query.region,
            [d.region for d in datasets if d.project == "cmip7"],
            "Pass --region <region> (e.g. glb) to restrict to one domain.",
        ),
    ]
    warnings: list[AmbiguityWarning] = []
    for field, constrained, raw_vals, suggestion in checks:
        if constrained:
            continue
        counts = Counter(v for v in raw_vals if v)
        if len(counts) > 1:
            top = [k for k, _ in counts.most_common(6)]
            warnings.append(
                AmbiguityWarning(
                    field=field,
                    distinct_count=len(counts),
                    top_values=top,
                    suggestion=suggestion,
                )
            )
    return warnings


def filter_complete_series(
    query: Query,
    datasets: list[DatasetRecord],
) -> tuple[list[DatasetRecord], list[str]]:
    """Keep only (project, model, variant) groups covering all queried exp x var combos."""
    if not datasets:
        return [], []
    exps = sorted(set(query.experiment_id))
    vars_ = sorted(set(query.variable_id))
    if exps and vars_:
        required: set[tuple[str | None, str | None]] = {(e, v) for e in exps for v in vars_}
    elif len(exps) > 1:
        required = {(e, None) for e in exps}
    elif len(vars_) > 1:
        required = {(None, v) for v in vars_}
    else:
        return datasets, []

    if len(required) <= 1:
        return datasets, []

    groups: dict[tuple[object, ...], list[DatasetRecord]] = {}
    preserved_ancillary: list[DatasetRecord] = []
    for ds in datasets:
        if vars_ and ds.variable_id not in vars_:
            preserved_ancillary.append(ds)
            continue
        gkey = (ds.project, ds.source_id, ds.variant_label)
        groups.setdefault(gkey, []).append(ds)

    kept: list[DatasetRecord] = []
    dropped_examples: list[str] = []
    dropped_groups = 0
    for (_proj, src, var), grp in groups.items():
        covered = {
            (ds.experiment_id if exps else None, ds.variable_id if vars_ else None) for ds in grp
        }
        missing = sorted(
            f"{e or '*'} / {v or '*'}" for e, v in required if (e, v) not in covered
        )
        if not missing:
            kept.extend(grp)
        else:
            dropped_groups += 1
            if len(dropped_examples) < 4:
                dropped_examples.append(f"{src} ({var or '?'}): missing {', '.join(missing[:2])}")

    if dropped_groups == 0:
        return [*kept, *preserved_ancillary], []
    notice = (
        f"Filtered out {dropped_groups} incomplete model/member series under --complete "
        f"({'; '.join(dropped_examples)})."
    )
    return [*kept, *preserved_ancillary], [notice]
