from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx

from cmipget import models as m
from cmipget.discovery.nodes import gather_bounded
from cmipget.discovery.parsing import _as_str, _is_valid_stac_item_id, parse_stac_feature
from cmipget.discovery.solr import search_solr_datasets

if TYPE_CHECKING:
    from cmipget.discovery.stac import ESGFStacClient

_SERIES_RE, _VER_RE = re.compile(r"CMIP6(?:\.[A-Za-z0-9_-]+){8}"), re.compile(r"v[0-9]{1,16}")
_LATEST_FIELDS = ("source_id", "experiment_id", "variable_id", "frequency", "variant_label",
                  "grid_label", "institution_id", "branding_suffix", "region", "table_id")

async def _check_status(client: ESGFStacClient, project: m.SingleProject, ds_id: str):
    if not _is_valid_stac_item_id(ds_id):
        return ("error", None, None, f"Invalid dataset_id: {ds_id!r}")
    enc, feat, saw_404, err = quote(ds_id, safe=""), None, False, None
    for _node, base, collection in client._iter_nodes(project):
        try:
            url = f"{base}/collections/{collection}/items/{enc}"
            feat = await client._request_json("GET", url)
            break
        except httpx.HTTPStatusError as exc:
            saw_404, err = (True, err) if exc.response.status_code == 404 else (saw_404, str(exc))
        except Exception as exc:
            err = str(exc)
    if feat is None:
        return (("not_found", None, None, "Dataset ID not found on STAC nodes.")
                if saw_404 and err is None else ("error", None, None, err or "STAC query failed."))
    if not isinstance(props := feat.get("properties") or {}, dict):
        return ("error", None, None, "Invalid STAC item properties.")
    if props.get("retracted") is True:
        return ("retracted", None, None, "Dataset was retracted.")
    if props.get("latest") is True:
        return ("current", ds_id, _as_str(props.get("version")), None)
    if props.get("latest") is not False:
        return ("error", None, None, "STAC did not confirm whether this version is current.")
    rec = parse_stac_feature(feat, project, client._node_order()[0])
    lq = m.Query(project=project, activity_id=rec.activity_id, latest=True, retracted=False,
                 limit=1, **{f: [v] for f in _LATEST_FIELDS if (v := getattr(rec, f))})
    try:
        if feats := (await client._fetch_raw_features(project, lq, max_items=1))[0]:
            lp = feats[0].get("properties") or {}
            ver = _as_str(lp.get("version")) if isinstance(lp, dict) else None
            return ("superseded", str(feats[0].get("id") or ""), ver, "Newer version published.")
    except Exception:
        pass
    return ("superseded", None, None, "latest=false; replacement lookup inconclusive.")

async def _solr_latest(client: ESGFStacClient, ds_id: str):
    series, _, version = ds_id.rpartition(".")
    if not _SERIES_RE.fullmatch(series) or not _VER_RE.fullmatch(version):
        return None, None
    _, act, inst, model, exp, mem, tbl, var, grid = series.split(".")
    q = m.Query(project="cmip6", activity_id=[act], institution_id=[inst], source_id=[model],
                experiment_id=[exp], variant_label=[mem], table_id=[tbl],
                variable_id=[var], grid_label=[grid])
    recs, notes = await search_solr_datasets(
        q, http_client=client._get_client(), timeout=client.timeout, health=client.discovery_health
    )
    ms = [r for r in recs
          if r.id.rpartition(".")[0] == series and _VER_RE.fullmatch(r.id.rpartition(".")[2])]
    if len(ms) != 1:
        return None, ("Solr conflicting versions." if ms else (" ".join(notes) or None))
    if ms[0].id != ds_id and int(ms[0].id.rsplit(".v", 1)[1]) <= int(version[1:]):
        return None, "Solr cannot confirm this version or a newer one."
    return ms[0], None

async def audit_manifest(client: ESGFStacClient, target: str | Any) -> m.AuditReport:
    """Audit manifest.json entries against STAC with CMIP6 Solr fallback."""
    p = Path(target).expanduser().resolve()
    mpath = p / "manifest.json" if p.is_dir() else p
    if not mpath.is_file():
        raise FileNotFoundError(f"Manifest not found: {mpath}")
    data = json.loads(await asyncio.to_thread(mpath.read_text, encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        raise ValueError(f"Invalid manifest format: {mpath}")
    rows, unique = [], {}
    for dest, meta in data["files"].items():
        if not isinstance(meta, dict):
            raise ValueError(f"Invalid manifest entry for {dest!r}")
        src, ds_id = str(meta.get("source") or "stac"), _as_str(meta.get("dataset_id"))
        proj = _as_str(meta.get("project"))
        rows.append((dest, meta, src, ds_id, proj))
        if (
            src not in ("catalog_probe", "guessed")
            and not src.startswith("cloud_zarr")
            and proj in ("cmip7", "cmip6")
            and ds_id
            and not ds_id.startswith("adopted.")
        ):
            unique[(proj, ds_id)] = None
    solr_files: dict[str, dict[str, m.FileAsset]] = {}
    async def _one(key):
        proj, ds_id = key
        st = await _check_status(client, proj, ds_id)
        if proj == "cmip6" and st[0] in ("not_found", "error"):
            latest, err = await _solr_latest(client, ds_id)
            if err:
                st = ("error", None, None, err)
            elif latest:
                state = "current" if latest.id == ds_id else "superseded"
                st = (state, latest.id, latest.version, "Latest version from Solr.")
                if state == "current":
                    solr_files[ds_id] = {f.filename: f for f in latest.files}
            elif st[0] == "not_found":
                st = ("not_found", None, None, "No matching version confirmed.")
        return key, st

    cache = dict(await gather_bounded(8, unique, _one))
    results, counts = [], Counter()
    for dest, meta, src, ds_id, proj in rows:
        fname = str(meta.get("filename") or Path(dest).name)
        if src in ("catalog_probe", "guessed") or (ds_id and ds_id.startswith("adopted.")):
            st_v, lid, lver, msg = ("unindexed", None, None, "Unindexed or adopted local file.")
        elif src.startswith("cloud_zarr"):
            st_v, lid, lver, msg = ("cloud_mirror", None, None, "Third-party cloud Zarr mirror.")
        elif proj in ("cmip7", "cmip6") and ds_id:
            st_v, lid, lver, msg = cache[(proj, ds_id)]
            if proj == "cmip6" and ds_id in solr_files:
                asset, sha = solr_files[ds_id].get(fname), _as_str(meta.get("sha256"))
                if not asset or (sha and (not asset.sha256 or asset.sha256.lower() != sha.lower())):
                    st_v, msg = "error", "Solr could not confirm file or SHA-256."
        else:
            st_v, lid, lver, msg = ("error", None, None, "Missing project or dataset_id.")
        counts[st_v] += 1
        results.append(m.AuditFileResult(
            filename=fname, dest_path=dest, dataset_id=ds_id, source=src, status=st_v,
            latest_dataset_id=lid, latest_version=lver, message=msg,
        ))
    return m.AuditReport(
        manifest_path=str(mpath), total=len(results), errors=counts["error"] + counts["not_found"],
        results=results, **{k: counts[k] for k in (
            "current", "retracted", "superseded", "unindexed", "cloud_mirror"
        )},
    )
