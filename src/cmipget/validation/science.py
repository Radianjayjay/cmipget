from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from cmipget.output.postprocess import NETCDF_LOCK
from cmipget.transfer.mirrors import load_local_roots
from cmipget.validation.manifest import load_manifest

_TEMP_UNITS = set(
    "k kelvin degc deg_c celsius degrees_celsius degree_celsius degrees_c degree_c °c".split()
)
_TEMP_VARS = frozenset({"tos", "tas", "tasmax", "tasmin", "ts", "ta", "thetao"})
_COORDS = (
    ("latitude", ("latitude", "lat", "nav_lat", "geolat", "tlat", "clat", "lat_u", "lat_v")),
    ("longitude", ("longitude", "lon", "nav_lon", "geolon", "tlong", "clon", "lon_u", "lon_v")),
    ("time", ("time",)),
)
_ATTRS = (
    ("source_id", "source_id"), ("experiment_id", "experiment_id"),
    ("variant_label", "member"), ("grid_label", "grid"), ("variable_id", "variable_id"),
)
_SUBDAILY_SECS = {
    "1hr": 3600, "1hrpt": 3600, "1hrcm": 3600,
    "3hr": 10800, "3hrpt": 10800,
    "6hr": 21600, "6hrpt": 21600, "6hrlev": 21600, "6hrplev": 21600, "6hrplevpt": 21600,
}
_DAILY_FREQS = frozenset({"day", "daily", "daypt"})
_MONTHLY_FREQS = frozenset({"mon", "monthly", "monpt", "monc"})
_ANNUAL_FREQS = frozenset({"yr", "year", "annual", "yrpt"})
_DECADAL_FREQS = frozenset({"dec", "decadal"})
_FREQS = frozenset(
    (*_SUBDAILY_SECS, *_DAILY_FREQS, *_MONTHLY_FREQS, *_ANNUAL_FREQS, *_DECADAL_FREQS, "fx")
)
_CAL_ALIAS = {
    "gregorian": "standard", "standard": "standard",
    "noleap": "365_day", "365_day": "365_day",
    "all_leap": "366_day", "366_day": "366_day",
}
_SCEN_PFX = ("ssp", "scen7-", "esm-scen7-", "esm-ssp")
_NC_ERR = (OSError, ValueError, TypeError, AttributeError, IndexError, RuntimeError, OverflowError)


def _norm_cal(cal: str | None) -> str | None:
    if not cal:
        return None
    low = str(cal).strip().lower()
    return _CAL_ALIAS.get(low, low)


def _date_key(d) -> tuple[int, int, int, int, int, int]:
    return (
        int(getattr(d, "year", 0)),
        int(getattr(d, "month", 0)),
        int(getattr(d, "day", 0)),
        int(getattr(d, "hour", 0)),
        int(getattr(d, "minute", 0)),
        int(getattr(d, "second", 0)),
    )


def _step(a, b, freq):
    if b <= a:
        return "overlap"
    if freq in _SUBDAILY_SECS:
        exp_s = _SUBDAILY_SECS[freq]
        if abs((b - a).total_seconds() - exp_s) > 1.0:
            return f"{freq} gap or irregular interval"
        return None
    if freq in _DAILY_FREQS and abs((b - a).total_seconds() - 86400.0) > 1.0:
        return "daily gap or irregular interval"
    if freq in _MONTHLY_FREQS and (b.year - a.year) * 12 + b.month - a.month != 1:
        return "monthly gap or duplicate"
    if freq in _ANNUAL_FREQS and b.year - a.year != 1:
        return "annual gap or duplicate"
    if freq in _DECADAL_FREQS and b.year - a.year != 10:
        return "decadal gap or duplicate"
    return None


def _inspect(ds, meta, nc):
    var = meta.get("variable_id") or getattr(ds, "variable_id", None)
    if not var or var not in ds.variables:
        raise ValueError(f"Missing target variable {var}")
    field = ds[var]
    field[(0,) * field.ndim], field[(-1,) * field.ndim]
    units = getattr(field, "units", "")
    issues = (
        ["missing units"] if not units else [f"review temperature units {units}"]
        if var in _TEMP_VARS and units.lower() not in _TEMP_UNITS else []
    )
    coords, fdims = {}, set(field.dimensions)
    explicit = str(getattr(field, "coordinates", "") or "").split()
    ordered_vars = [
        *((n, ds.variables[n]) for n in explicit if n in ds.variables),
        *((n, v) for n, v in ds.variables.items() if n not in explicit),
    ]
    for name, v in ordered_vars:
        if set(v.dimensions) <= fdims:
            std, ax, lo = getattr(v, "standard_name", ""), getattr(v, "axis", ""), name.lower()
            for k, ns in _COORDS:
                if k not in coords and (std == k or lo in ns or (k == "time" and ax == "T")):
                    coords[k] = name
    branding = str(getattr(ds, "branding_suffix", "") or meta.get("branding_suffix") or "")
    region = str(getattr(ds, "region", "") or meta.get("region") or "")
    table_id = str(getattr(ds, "table_id", "") or meta.get("table_id") or "")
    non_time_dims = [d for d in field.dimensions if d not in (
        set(ds[coords["time"]].dimensions) if "time" in coords else set()
    )]
    is_hm = "-hm-" in branding or branding.endswith("-hm") or len(non_time_dims) == 0
    is_unstructured = any(d.lower() in ("ncells", "cell", "nmesh2d_face") for d in non_time_dims)
    is_zonal = len(non_time_dims) >= 1 and "latitude" in coords and not any(
        d.lower() in ("lon", "longitude", "x", "i", "ni", "rlon") for d in non_time_dims
    ) and len(non_time_dims) <= 2
    for key in ("latitude", "longitude"):
        if key not in coords:
            if is_hm or is_unstructured or (key == "longitude" and is_zonal):
                continue
            issues.append(f"unresolved {key}")
        else:
            ds[coords[key]][(0,) * ds[coords[key]].ndim]
    issues += [
        f"{a} mismatch: {v} vs {meta[k]}"
        for a, k in _ATTRS if (v := getattr(ds, a, None)) and meta.get(k) and v != meta[k]
    ]
    freq, dates = str(getattr(ds, "frequency", "")).lower(), []
    if "time" in coords:
        t = ds[coords["time"]]
        if t.ndim != 1 or not len(t):
            raise ValueError("Invalid time axis")
        cal_raw = getattr(t, "calendar", None) or "standard"
        dates = nc.num2date(t[:], t.units, calendar=cal_raw)
        if freq not in _FREQS:
            issues.append("cadence not checked")
        for a, b in zip(dates, dates[1:], strict=False):
            if problem := _step(a, b, freq):
                issues.append(f"{problem}: {a} to {b}")
                if len(issues) >= 50:
                    issues.append("Further intervals omitted")
                    break
    elif freq != "fx":
        issues.append("missing time")
    tdims = set(ds[coords["time"]].dimensions) if "time" in coords else set()
    return dict(
        model=getattr(ds, "source_id", None) or meta.get("source_id"),
        experiment=getattr(ds, "experiment_id", None) or meta.get("experiment_id"),
        dimensions={k: len(ds.dimensions[k]) for k in field.dimensions if k not in tdims},
        member=getattr(ds, "variant_label", "") or meta.get("member") or "",
        grid=getattr(ds, "grid_label", "") or meta.get("grid") or "",
        branding_suffix=branding, region=region, table_id=table_id,
        variable=var, units=units, coordinates=coords, frequency=freq,
        calendar=_norm_cal(dates[0].calendar) if len(dates) else None, ntime=len(dates),
        start=str(dates[0]) if len(dates) else None, end=str(dates[-1]) if len(dates) else None,
        issues=issues,
    ), (dates[0], dates[-1]) if len(dates) else None


def scientific_audit(
    path: str | Path, *, local_roots: list[str] | None = None,
    expected: dict[str, set[str]] | None = None,
) -> dict:
    try:
        import netCDF4 as nc
    except (ImportError, OSError) as exc:
        return dict(status="unavailable", detail=f"Install cmipget[science]: {exc}", files=[])
    mp, files = load_manifest(path)
    root = mp.parent.resolve()
    allowed = [root, *load_local_roots(local_roots)]
    rows, groups, coverage, variants = [], defaultdict(list), defaultdict(set), defaultdict(set)
    for name, meta in files.items():
        dest = (Path(name) if Path(name).is_absolute() else (root / name)).resolve()
        if not any(dest.is_relative_to(ar) for ar in allowed):
            raise ValueError(f"Outside manifest directory: {name}")
        try:
            with NETCDF_LOCK, nc.Dataset(dest) as ds:
                row, span = _inspect(ds, meta, nc)
            if span:
                key = tuple(
                    row[k]
                    for k in (
                        "model", "variable", "frequency", "member", "grid",
                        "branding_suffix", "region", "table_id",
                    )
                )
                groups[(*key, row["experiment"])].append((*span, row))
                variants[(row["model"], row["variable"], row["frequency"])].add(
                    (row["member"], row["grid"])
                )
            coverage[str(row["model"])].add(str(row["experiment"]))
        except _NC_ERR as exc:
            row = dict(issues=[f"{type(exc).__name__}: {exc}"])
        rows.append(dict(filename=name, **row))
    for key, series in groups.items():
        series.sort(key=lambda x: _date_key(x[0]))
        exp = str(key[-1])
        exp_l = exp.lower()
        hist_key = (*key[:-1], "esm-hist" if exp_l.startswith("esm-") else "historical")
        if exp_l.startswith(_SCEN_PFX) and (hist := groups.get(hist_key)):
            series = [max(hist, key=lambda x: _date_key(x[1])), *series]
        for (_, end, prev), (start, _, row) in zip(series, series[1:], strict=False):
            if list(prev["dimensions"].items()) != list(row["dimensions"].items()):
                row["issues"].append("non-time dimensions changed")
            if prev["units"] != row["units"]:
                row["issues"].append("units changed")
            if prev["calendar"] != row["calendar"]:
                row["issues"].append("calendar changed")
            elif problem := _step(end, start, row["frequency"]):
                row["issues"].append(f"{problem}: {end} to {start}")
    mixes = [list(k) for k, v in variants.items() if len(v) > 1]
    req = expected or {k: set().union(*coverage.values()) for k in coverage}
    gaps = {k: sorted(w - coverage[k]) for k, w in req.items() if w - coverage[k]}
    return dict(
        status="review" if not rows or mixes or gaps or any(r["issues"] for r in rows) else "ok",
        files=rows, coverage={k: sorted(v) for k, v in coverage.items()},
        mixed_members_or_grids=mixes, missing_experiments=gaps,
    )
