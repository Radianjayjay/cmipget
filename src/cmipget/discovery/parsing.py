from __future__ import annotations

import math
import re
from typing import Any

from cmipget.core.security import has_control_chars, is_safe_http_url
from cmipget.discovery.semantics import (
    file_overlaps_years,
    parse_filename_years,
)
from cmipget.models import (
    DatasetRecord,
    FileAsset,
    Query,
    SingleProject,
)

_SHARED_FILTER_ATTRS = (
    "source_id",
    "experiment_id",
    "variable_id",
    "frequency",
    "realm",
    "variant_label",
    "grid_label",
    "activity_id",
    "institution_id",
)

_OCEAN_REALMS = {"ocean", "ocnBgchem", "seaIce"}
_ATMOS_REALMS = {"atmos", "land", "aerosol", "atmosChem", "landIce"}

_DT_YEAR_RE = re.compile(r"^\s*(\d{4})\b")


def _valid_nonneg_int(val: Any) -> int | None:
    if (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(val)
        and val >= 0
    ):
        return int(val)
    return None


def _is_valid_stac_item_id(item_id: str) -> bool:
    return bool(
        item_id
        and item_id not in (".", "..")
        and "/" not in item_id
        and "\\" not in item_id
        and not has_control_chars(item_id)
    )


def _parse_dt_year(dt: str | None) -> int | None:
    if not dt:
        return None
    m = _DT_YEAR_RE.match(dt)
    return int(m.group(1)) if m else None


def parse_multihash_sha256(checksum: str | None) -> str | None:
    """Decode STAC file:checksum multihash (1220 + 64 hex) or plain 64-char SHA-256."""
    if not checksum:
        return None
    s = checksum.strip().lower()
    if s.startswith("1220") and len(s) == 68 and all(c in "0123456789abcdef" for c in s[4:]):
        return s[4:]
    if len(s) == 64 and all(c in "0123456789abcdef" for c in s):
        return s
    return None


def _as_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x) for x in val if x is not None]
    if val is None:
        return []
    return [str(val)]


def _as_str(val: Any) -> str | None:
    if isinstance(val, list):
        return str(val[0]) if val else None
    return str(val) if val is not None else None


def build_cql2_filter(query: Query, project: SingleProject) -> dict[str, Any] | None:
    """Build a STAC CQL2-JSON filter for a single CMIP project."""
    args: list[dict[str, Any]] = []
    field_map: list[tuple[str, list[str]]] = [
        ("source_id", query.source_id),
        ("experiment_id", query.experiment_id),
        ("variable_id", query.variable_id),
        ("frequency", query.frequency),
        ("realm", query.realm),
        ("variant_label", query.variant_label),
        ("grid_label", query.grid_label),
        ("activity_id", query.activity_id),
        ("institution_id", query.institution_id),
    ]
    if project == "cmip7":
        field_map.extend(
            [
                ("variable_branding_suffix", query.branding_suffix),
                ("region", query.region),
            ]
        )
    else:
        field_map.append(("table_id", query.table_id))

    for stac_field, values in field_map:
        if not values:
            continue
        prop = {"property": f"{project}:{stac_field}"}
        if len(values) == 1:
            args.append({"op": "=", "args": [prop, values[0]]})
        else:
            args.append({"op": "in", "args": [prop, values]})

    if query.latest:
        args.append({"op": "=", "args": [{"property": "latest"}, True]})
    if not query.retracted:
        args.append({"op": "=", "args": [{"property": "retracted"}, False]})

    if not args:
        return None
    if len(args) == 1:
        return args[0]
    return {"op": "and", "args": args}


def parse_stac_feature(
    feature: dict[str, Any],
    project: SingleProject,
    node_name: str,
) -> DatasetRecord:
    """Convert a raw ESGF-NG STAC feature dict into a DatasetRecord."""
    props = feature.get("properties") or {}
    if not isinstance(props, dict):
        props = {}
    pfx = f"{project}:"
    files: list[FileAsset] = []
    globus_url: str | None = None
    kerchunk_url: str | None = None

    assets = feature.get("assets") or {}
    if isinstance(assets, dict):
        for key, asset in assets.items():
            if (
                not isinstance(asset, dict)
                or not isinstance(key, str)
                or has_control_chars(key)
                or "/" in key
                or "\\" in key
                or key in (".", "..")
                or any(c.isspace() for c in key)
            ):
                continue
            href = asset.get("href")
            if not is_safe_http_url(href):
                continue
            proto = asset.get("protocol")
            if key == "globus" or proto == "globus":
                if not globus_url:
                    globus_url = str(href)
                continue
            if proto == "kerchunk" or asset.get("type") == "application/kerchunk":
                if not kerchunk_url:
                    kerchunk_url = str(href)
                continue
            if not key.endswith(".nc") or ".." in key:
                continue

            alt_urls: list[str] = []
            alt_map = asset.get("alternate")
            if isinstance(alt_map, dict):
                for alt in alt_map.values():
                    if isinstance(alt, dict):
                        ahref = alt.get("href")
                        if is_safe_http_url(ahref) and ahref != href and ahref not in alt_urls:
                            alt_urls.append(str(ahref))

            yr_range = parse_filename_years(key)
            files.append(
                FileAsset(
                    filename=key,
                    href=str(href),
                    alternate_urls=alt_urls,
                    size_bytes=_valid_nonneg_int(asset.get("file:size")),
                    sha256=parse_multihash_sha256(_as_str(asset.get("file:checksum"))),
                    local_path=_as_str(asset.get("file:local_path")),
                    tracking_id=_as_str(asset.get(f"{pfx}tracking_id")),
                    node=_as_str(asset.get("alternate:name")),
                    start_year=yr_range[0] if yr_range else None,
                    end_year=yr_range[1] if yr_range else None,
                )
            )

    return DatasetRecord(
        id=str(feature.get("id", "")),
        project=project,
        source_id=_as_str(props.get(f"{pfx}source_id")),
        experiment_id=_as_str(props.get(f"{pfx}experiment_id")),
        variable_id=_as_str(props.get(f"{pfx}variable_id")),
        branding_suffix=_as_str(props.get(f"{pfx}variable_branding_suffix")),
        branded_name=_as_str(props.get(f"{pfx}variable_branded_name")),
        table_id=_as_str(props.get(f"{pfx}table_id")),
        frequency=_as_str(props.get(f"{pfx}frequency")),
        realm=_as_list(props.get(f"{pfx}realm")),
        region=_as_str(props.get(f"{pfx}region")),
        variant_label=_as_str(props.get(f"{pfx}variant_label")),
        grid_label=_as_str(props.get(f"{pfx}grid_label")),
        activity_id=_as_list(props.get(f"{pfx}activity_id")),
        institution_id=_as_str(props.get(f"{pfx}institution_id")),
        version=_as_str(props.get("version")),
        start_datetime=_as_str(props.get("start_datetime")),
        end_datetime=_as_str(props.get("end_datetime")),
        total_size_bytes=_valid_nonneg_int(props.get("size")),
        files=files,
        globus_url=globus_url,
        kerchunk_url=kerchunk_url,
        pid=_as_str(props.get(f"{pfx}pid")),
        discovery_node=node_name,
    )


def _apply_dataset_years_precheck(
    records: list[DatasetRecord], year_range: tuple[int, int] | None
) -> list[DatasetRecord]:
    if year_range is None:
        return records
    kept: list[DatasetRecord] = []
    for rec in records:
        sy = _parse_dt_year(rec.start_datetime)
        ey = _parse_dt_year(rec.end_datetime)
        if (
            sy is not None
            and ey is not None
            and sy <= ey
            and not file_overlaps_years((sy, ey), year_range)
        ):
            continue
        kept.append(rec)
    return kept


def _apply_years_filter(
    records: list[DatasetRecord], year_range: tuple[int, int] | None
) -> list[DatasetRecord]:
    if year_range is None:
        return records
    filtered: list[DatasetRecord] = []
    for rec in records:
        if not rec.files:
            sy = _parse_dt_year(rec.start_datetime)
            ey = _parse_dt_year(rec.end_datetime)
            if sy is not None and ey is not None and sy <= ey:
                if file_overlaps_years((sy, ey), year_range):
                    filtered.append(rec)
                continue
            filtered.append(rec)
            continue
        kept = [
            f
            for f in rec.files
            if file_overlaps_years(
                (f.start_year, f.end_year)
                if f.start_year is not None and f.end_year is not None
                else None,
                year_range,
            )
        ]
        if kept:
            total_sz = (
                sum(f.size_bytes or 0 for f in kept)
                if all(f.size_bytes is not None for f in kept)
                else None
            )
            filtered.append(rec.model_copy(update={"files": kept, "total_size_bytes": total_sz}))
    return filtered


def _merge_dataset_records(
    stac_records: list[DatasetRecord], solr_records: list[DatasetRecord]
) -> tuple[list[DatasetRecord], int, int]:
    """Merge Solr CMIP6 records into STAC records by ID or facet key without duplicating."""

    def _fkey(d: DatasetRecord) -> tuple[str, ...] | None:
        vals = (
            d.source_id,
            d.experiment_id,
            d.variant_label,
            d.table_id,
            d.variable_id,
            d.grid_label,
            d.version,
        )
        return tuple(str(v) for v in vals) if all(vals) else None

    merged = list(stac_records)
    by_id = {d.id: d for d in merged if d.id}
    by_key = {k: d for d in merged if (k := _fkey(d)) is not None}
    added_ds = merged_rep = 0

    for s_ds in solr_records:
        target = by_id.get(s_ds.id) or (by_key.get(k) if (k := _fkey(s_ds)) else None)
        if target is None:
            merged.append(s_ds)
            if s_ds.id:
                by_id[s_ds.id] = s_ds
            if (k := _fkey(s_ds)) is not None:
                by_key[k] = s_ds
            added_ds += 1
            continue
        fmap = {f.filename: f for f in target.files}
        for sf in s_ds.files:
            tf = fmap.get(sf.filename)
            if tf is None:
                target.files.append(sf)
                fmap[sf.filename] = sf
                continue
            if tf.sha256 and sf.sha256 and tf.sha256.lower() != sf.sha256.lower():
                continue
            if tf.size_bytes and sf.size_bytes and tf.size_bytes != sf.size_bytes:
                continue
            seen = {tf.href, *tf.alternate_urls}
            for u in (sf.href, *sf.alternate_urls):
                if u not in seen:
                    tf.alternate_urls.append(u)
                    seen.add(u)
                    merged_rep += 1
            tf.sha256 = tf.sha256 or sf.sha256
            tf.size_bytes = tf.size_bytes if tf.size_bytes is not None else sf.size_bytes
            tf.tracking_id = tf.tracking_id or sf.tracking_id
            tf.local_path = tf.local_path or sf.local_path
    return merged, added_ds, merged_rep
