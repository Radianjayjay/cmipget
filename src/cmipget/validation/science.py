"""Local CF checks. Only declared daily, monthly and annual series infer gaps."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

from cmipget.output.postprocess import NETCDF_LOCK
from cmipget.transfer.mirrors import load_local_roots


def _step(a, b, frequency):
    if b <= a:
        return "overlap"
    if frequency in ("day", "daily"):
        if (b - a).total_seconds() != 86400:
            return "daily gap or irregular interval"
    elif frequency in ("mon", "monthly"):
        if (b.year - a.year) * 12 + b.month - a.month != 1:
            return "monthly gap or duplicate"
    elif frequency in ("yr", "year", "annual") and b.year - a.year != 1:
        return "annual gap or duplicate"
    return None


def _inspect(ds, meta, nc):
    var = meta.get("variable_id") or getattr(ds, "variable_id", None)
    if not var or var not in ds.variables:
        raise ValueError(f"Missing target variable {var}")
    field = ds[var]
    for index in (0, -1):
        field[(index,) * field.ndim]
    issues = []
    units = getattr(field, "units", "")
    if not units:
        issues.append("missing units")
    elif var in ("tos", "tas") and units.lower() not in (
        "k",
        "kelvin",
        "degc",
        "deg_c",
        "celsius",
        "degrees_celsius",
        "degree_celsius",
        "degrees_c",
        "degree_c",
        "°c",
    ):
        issues.append(f"review temperature units {units}")
    coords = {}
    for name, v in ds.variables.items():
        if not set(v.dimensions) <= set(field.dimensions):
            continue
        std = getattr(v, "standard_name", "")
        for key, names in (
            ("latitude", ("latitude", "lat", "nav_lat")),
            ("longitude", ("longitude", "lon", "nav_lon")),
            ("time", ("time",)),
        ):
            if (
                std == key
                or name.lower() in names
                or (key == "time" and getattr(v, "axis", "") == "T")
            ):
                coords[key] = name
    for key in ("latitude", "longitude"):
        if key not in coords:
            issues.append(f"unresolved {key}")
        else:
            v = ds[coords[key]]
            v[(0,) * v.ndim]
    for attr, key in (
        ("source_id", "source_id"),
        ("experiment_id", "experiment_id"),
        ("variant_label", "member"),
        ("grid_label", "grid"),
        ("variable_id", "variable_id"),
    ):
        value = getattr(ds, attr, None)
        if value and meta.get(key) and value != meta[key]:
            issues.append(f"{attr} mismatch: {value} vs {meta[key]}")
    freq = str(getattr(ds, "frequency", "")).lower()
    dates = []
    if "time" in coords:
        t = ds[coords["time"]]
        if t.ndim != 1 or not len(t):
            raise ValueError("Invalid time axis")
        dates = nc.num2date(t[:], t.units, calendar=getattr(t, "calendar", "standard"))
        if freq not in ("day", "daily", "mon", "monthly", "yr", "year", "annual"):
            issues.append("cadence not checked")
        for a, b in zip(dates, dates[1:], strict=False):
            problem = _step(a, b, freq)
            if problem:
                issues.append(f"{problem}: {a} to {b}")
                if len(issues) >= 50:
                    issues.append("Further intervals omitted")
                    break
    elif freq != "fx":
        issues.append("missing time")
    return dict(
        model=getattr(ds, "source_id", None) or meta.get("source_id"),
        experiment=getattr(ds, "experiment_id", None) or meta.get("experiment_id"),
        dimensions={
            k: len(ds.dimensions[k])
            for k in field.dimensions
            if "time" not in coords or k not in ds[coords["time"]].dimensions
        },
        member=getattr(ds, "variant_label", "") or meta.get("member") or "",
        grid=getattr(ds, "grid_label", "") or meta.get("grid") or "",
        variable=var,
        units=units,
        coordinates=coords,
        frequency=freq,
        calendar=dates[0].calendar if len(dates) else None,
        ntime=len(dates),
        start=str(dates[0]) if len(dates) else None,
        end=str(dates[-1]) if len(dates) else None,
        issues=issues,
    ), (dates[0], dates[-1]) if len(dates) else None


def scientific_audit(
    path: str | Path,
    *,
    local_roots: list[str] | None = None,
    expected: dict[str, set[str]] | None = None,
) -> dict:
    try:
        import netCDF4 as nc
    except (ImportError, OSError) as exc:
        return dict(status="unavailable", detail=f"Install cmipget[science]: {exc}", files=[])
    p = Path(path).expanduser().resolve()
    if p.is_dir():
        p = p / "manifest.json"
    root = p.parent.resolve()
    allowed_roots = [root, *load_local_roots(local_roots)]
    manifest = json.loads(p.read_text(encoding="utf8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise ValueError("Expected a cmipget manifest with a files map")
    files = manifest["files"]
    rows = []
    groups = defaultdict(list)
    coverage = defaultdict(set)
    variants = defaultdict(set)
    for name, meta in files.items():
        if not isinstance(meta, dict):
            raise ValueError("Invalid manifest entry")
        raw_dest = Path(name)
        dest = (raw_dest if raw_dest.is_absolute() else (root / raw_dest)).resolve()
        if not any(dest.is_relative_to(ar) for ar in allowed_roots):
            raise ValueError(f"Outside manifest directory: {name}")
        try:
            with NETCDF_LOCK, nc.Dataset(dest) as ds:
                row, span = _inspect(ds, meta, nc)
            if span:
                key = tuple(row[k] for k in ("model", "variable", "frequency", "member", "grid"))
                groups[(*key, row["experiment"])].append((*span, row))
                variants[key[:3]].add(key[3:])
            coverage[str(row["model"])].add(str(row["experiment"]))
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            IndexError,
            RuntimeError,
            OverflowError,
        ) as exc:
            row = dict(issues=[f"{type(exc).__name__}: {exc}"])
        rows.append(dict(filename=name, **row))
    for key, series in groups.items():
        series.sort(key=lambda x: str(x[0]))
        experiment = str(key[-1])
        if experiment.startswith(("ssp", "scen7-", "esm-scen7-")):
            history = "esm-hist" if experiment.startswith("esm-") else "historical"
            hist = groups.get((*key[:-1], history))
            if hist:
                series = [max(hist, key=lambda x: str(x[1])), *series]
        for (_, end, prev), (start, _, row) in zip(series, series[1:], strict=False):
            if list(prev["dimensions"].items()) != list(row["dimensions"].items()):
                row["issues"].append("non-time dimensions changed")
            if prev["units"] != row["units"]:
                row["issues"].append("units changed")
            if prev["calendar"] != row["calendar"]:
                row["issues"].append("calendar changed")
                continue
            problem = _step(end, start, row["frequency"])
            if problem:
                row["issues"].append(f"{problem}: {end} to {start}")
    mixes = [list(key) for key, v in variants.items() if len(v) > 1]
    experiments = set().union(*coverage.values())
    requested = expected or {k: experiments for k in coverage}
    gaps = {
        k: sorted(wanted - coverage[k]) for k, wanted in requested.items() if wanted - coverage[k]
    }
    return dict(
        status="review" if not rows or mixes or gaps or any(r["issues"] for r in rows) else "ok",
        files=rows,
        coverage={k: sorted(v) for k, v in coverage.items()},
        mixed_members_or_grids=mixes,
        missing_experiments=gaps,
    )
