from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx

from cmipget.discovery.nodes import NODES
from cmipget.discovery.parsing import (
    _as_str,
    _is_valid_stac_item_id,
    parse_stac_feature,
)
from cmipget.discovery.solr import search_solr_datasets
from cmipget.models import (
    AuditFileResult,
    AuditReport,
    DatasetRecord,
    FileAsset,
    Query,
    SingleProject,
)

if TYPE_CHECKING:
    from cmipget.discovery.stac import ESGFStacClient


async def _check_dataset_status(
    client: ESGFStacClient,
    project: SingleProject,
    dataset_id: str,
) -> tuple[str, str | None, str | None, str | None]:
    """Inspect remote STAC item status: (status, latest_dataset_id, latest_ver, msg)."""
    if not _is_valid_stac_item_id(dataset_id):
        return ("error", None, None, f"Invalid dataset_id: {dataset_id!r}")
    encoded_id = quote(dataset_id, safe="")
    found_feat: dict[str, Any] | None = None
    saw_not_found = False
    last_err: str | None = None

    for node_name in client._node_order():
        base_url, cols = NODES[node_name]
        col_id = cols[project]
        try:
            found_feat = await client._request_json(
                "GET", f"{base_url}/collections/{col_id}/items/{encoded_id}"
            )
            break
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                saw_not_found = True
                continue
            last_err = str(exc)
        except Exception as exc:
            last_err = str(exc)

    if found_feat is None:
        if saw_not_found and last_err is None:
            return ("not_found", None, None, "Dataset ID not found on queried STAC nodes.")
        return ("error", None, None, last_err or "Failed to query STAC item.")

    props = found_feat.get("properties") or {}
    if not isinstance(props, dict):
        return ("error", None, None, "Invalid STAC item properties.")
    if props.get("retracted") is True:
        return ("retracted", None, None, "Dataset was retracted.")
    if props.get("latest") is True:
        return ("current", dataset_id, _as_str(props.get("version")), None)

    if props.get("latest") is not False:
        return ("error", None, None, "STAC did not confirm whether this version is current.")

    rec = parse_stac_feature(found_feat, project, client._node_order()[0])
    latest_q = Query(
        project=project,
        source_id=[rec.source_id] if rec.source_id else [],
        experiment_id=[rec.experiment_id] if rec.experiment_id else [],
        variable_id=[rec.variable_id] if rec.variable_id else [],
        frequency=[rec.frequency] if rec.frequency else [],
        variant_label=[rec.variant_label] if rec.variant_label else [],
        grid_label=[rec.grid_label] if rec.grid_label else [],
        activity_id=rec.activity_id,
        institution_id=[rec.institution_id] if rec.institution_id else [],
        branding_suffix=[rec.branding_suffix] if rec.branding_suffix else [],
        region=[rec.region] if rec.region else [],
        table_id=[rec.table_id] if rec.table_id else [],
        latest=True,
        retracted=False,
        limit=1,
    )
    try:
        feats, _, _ = await client._fetch_raw_features(project, latest_q, max_items=1)
        if feats:
            lprops = feats[0].get("properties") or {}
            return (
                "superseded",
                str(feats[0].get("id") or ""),
                _as_str(lprops.get("version")) if isinstance(lprops, dict) else None,
                "A newer non-retracted dataset version is published.",
            )
    except Exception:
        pass
    return (
        "superseded",
        None,
        None,
        "Dataset is marked latest=false; replacement lookup inconclusive.",
    )


async def _solr_latest(
    client: ESGFStacClient, dataset_id: str
) -> tuple[DatasetRecord | None, str | None]:
    """Look up the exact CMIP6 series, including institution, member and grid."""
    series, _, version = dataset_id.rpartition(".")
    if not re.fullmatch(r"CMIP6(?:\.[A-Za-z0-9_-]+){8}", series) or not re.fullmatch(
        r"v[0-9]{1,16}", version
    ):
        return None, None
    _, activity, institution, model, experiment, member, table, variable, grid = series.split(".")
    query = Query(
        project="cmip6",
        activity_id=[activity],
        institution_id=[institution],
        source_id=[model],
        experiment_id=[experiment],
        variant_label=[member],
        table_id=[table],
        variable_id=[variable],
        grid_label=[grid],
    )
    records, notes = await search_solr_datasets(
        query,
        http_client=client._get_client(),
        timeout=client.timeout,
        health=client.discovery_health,
    )
    matches = [
        r
        for r in records
        if r.id.rpartition(".")[0] == series
        and re.fullmatch(r"v[0-9]{1,16}", r.id.rpartition(".")[2])
    ]
    if len(matches) > 1:
        return None, "Solr reports conflicting latest versions."
    if not matches:
        return None, " ".join(notes) or None
    latest = matches[0]
    if latest.id != dataset_id and int(latest.id.rsplit(".v", 1)[1]) <= int(version[1:]):
        return None, "Solr cannot confirm this version or a newer one."
    return latest, None


async def audit_manifest(client: ESGFStacClient, target: str | Any) -> AuditReport:
    """Audit manifest.json entries against STAC with CMIP6 Solr fallback."""
    p = Path(target).expanduser().resolve()
    manifest_path = p / "manifest.json" if p.is_dir() else p
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")
    raw_text = await asyncio.to_thread(manifest_path.read_text, encoding="utf-8")
    data = json.loads(raw_text)
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        raise ValueError(f"Invalid manifest format: {manifest_path}")

    files_items = list(data["files"].items())
    for dest_str, meta in files_items:
        if not isinstance(meta, dict):
            raise ValueError(f"Invalid manifest entry for {dest_str!r}")

    unique_keys: list[tuple[SingleProject, str]] = []
    seen_keys: set[tuple[SingleProject, str]] = set()
    for _dest_str, meta in files_items:
        source = str(meta.get("source") or "stac")
        if source in ("catalog_probe", "guessed") or source.startswith("cloud_zarr"):
            continue
        ds_id = _as_str(meta.get("dataset_id"))
        proj = _as_str(meta.get("project"))
        if proj in ("cmip7", "cmip6") and ds_id:
            ckey: tuple[SingleProject, str] = (proj, ds_id)  # type: ignore[assignment]
            if ckey not in seen_keys:
                seen_keys.add(ckey)
                unique_keys.append(ckey)

    sem = asyncio.Semaphore(8)

    solr_files: dict[str, dict[str, FileAsset]] = {}

    async def _check_one(
        proj: SingleProject, ds_id: str
    ) -> tuple[tuple[SingleProject, str], tuple[str, str | None, str | None, str | None]]:
        async with sem:
            status = await _check_dataset_status(client, proj, ds_id)
            if proj == "cmip6" and status[0] in ("not_found", "error"):
                latest, error = await _solr_latest(client, ds_id)
                if error:
                    status = ("error", None, None, error)
                elif latest:
                    state = "current" if latest.id == ds_id else "superseded"
                    status = (state, latest.id, latest.version, "Latest version from Solr.")
                    if state == "current":
                        solr_files[ds_id] = {f.filename: f for f in latest.files}
                elif status[0] == "not_found":
                    status = ("not_found", None, None, "No matching version confirmed.")
            return (proj, ds_id), status

    cache: dict[tuple[str, str], tuple[str, str | None, str | None, str | None]] = {}
    if unique_keys:
        checked = await asyncio.gather(*(_check_one(pr, di) for pr, di in unique_keys))
        for k, v in checked:
            cache[k] = v

    results: list[AuditFileResult] = []
    counts: Counter[str] = Counter()
    msg: str | None

    for dest_str, meta in files_items:
        fname = str(meta.get("filename") or Path(dest_str).name)
        source = str(meta.get("source") or "stac")
        ds_id = _as_str(meta.get("dataset_id"))
        proj = _as_str(meta.get("project"))

        if source in ("catalog_probe", "guessed"):
            st: Any = "unindexed"
            latest_id, latest_ver, msg = (
                None,
                None,
                "Unindexed probe file; STAC retraction/version cannot be verified.",
            )
        elif source.startswith("cloud_zarr"):
            st = "cloud_mirror"
            latest_id, latest_ver, msg = (
                None,
                None,
                "Third-party cloud Zarr mirror export; ESGF STAC audit not applicable.",
            )
        elif proj in ("cmip7", "cmip6") and ds_id:
            st, latest_id, latest_ver, msg = cache[(proj, ds_id)]
            if proj == "cmip6" and ds_id in solr_files:
                asset = solr_files[ds_id].get(fname)
                sha = _as_str(meta.get("sha256"))
                if not asset:
                    st, msg = "error", "Solr did not confirm this file."
                elif sha and (not asset.sha256 or asset.sha256.lower() != sha.lower()):
                    st, msg = "error", "Solr could not confirm the manifest SHA-256."
        else:
            st, latest_id, latest_ver, msg = (
                "error",
                None,
                None,
                "Missing project or dataset_id in manifest entry.",
            )

        counts[st] += 1
        results.append(
            AuditFileResult(
                filename=fname,
                dest_path=dest_str,
                dataset_id=ds_id,
                source=source,
                status=st,
                latest_dataset_id=latest_id,
                latest_version=latest_ver,
                message=msg,
            )
        )

    return AuditReport(
        manifest_path=str(manifest_path),
        total=len(results),
        current=counts["current"],
        retracted=counts["retracted"],
        superseded=counts["superseded"],
        unindexed=counts["unindexed"],
        cloud_mirror=counts["cloud_mirror"],
        errors=counts["error"] + counts["not_found"],
        results=results,
    )
