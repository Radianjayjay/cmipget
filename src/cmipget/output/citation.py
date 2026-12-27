"""Deterministic lockfiles, paper citations, and exact dataset reproduction."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from cmipget import models as m
from cmipget.core.paths import is_safe_nc_name, safe_rel_path
from cmipget.core.security import is_safe_http_url
from cmipget.core.storage import _atomic_write_json
from cmipget.discovery.parsing import parse_stac_feature
from cmipget.discovery.solr import lookup_solr_replicas
from cmipget.discovery.stac import ESGFStacClient
from cmipget.planning.planner import build_plan
from cmipget.transfer.mirrors import MirrorRule
from cmipget.validation.manifest import load_manifest

CiteFormat = Literal["markdown", "bibtex", "json", "csv"]
_LOCK_SCHEMA_VERSION = 1
_KEY_CLEAN_RE = re.compile(r"[^A-Za-z0-9_]+")
_CMIPGET_BIBTEX = (
    "@software{cmipget,\n"
    "  author    = {Ren, Jie},\n"
    "  title     = {cmipget: Agent-ready CMIP7 and CMIP6 climate model data downloader},\n"
    "  year      = {2026},\n"
    "  publisher = {Zenodo},\n"
    "  doi       = {10.5281/zenodo.24618867},\n"
    "  url       = {https://github.com/Radianjayjay/cmipget}\n"
    "}"
)
_CMIPGET_TEXT = (
    "Ren, J. (2026). cmipget: Agent-ready CMIP7 and CMIP6 climate model data downloader "
    "[Computer software]. Zenodo. https://doi.org/10.5281/zenodo.24618867"
)


def _pid_url(pid: str | None) -> str | None:
    if not pid or not (raw := str(pid).strip()):
        return None
    low = raw.lower()
    if low.startswith(("http://", "https://")):
        url = raw
    elif low.startswith("hdl:"):
        url = f"https://hdl.handle.net/{raw[4:].lstrip('/')}"
    elif low.startswith("doi:"):
        url = f"https://doi.org/{raw[4:].lstrip('/')}"
    elif raw.startswith("10."):
        url = f"https://doi.org/{raw}"
    elif raw.startswith("21."):
        url = f"https://hdl.handle.net/{raw}"
    else:
        return None
    return url if is_safe_http_url(url) and not any(c in url for c in "{}()<>") else None


def _dataset_version_from_id(ds_id: str | None, explicit: str | None) -> str | None:
    if explicit:
        return str(explicit)
    if ds_id and "." in ds_id:
        tail = ds_id.rsplit(".", 1)[-1]
        if tail.startswith("v") and tail[1:].isdigit():
            return tail
    return None


def _normalize_lock_entries(
    target: str | Path | m.DownloadPlan,
) -> tuple[str, list[dict[str, Any]]]:
    layout = "compact"
    by_ds: dict[str, dict[str, Any]] = {}

    def _add(
        *,
        ds_id: str,
        project: str,
        source_id: str | None,
        experiment_id: str | None,
        variable_id: str | None,
        member: str | None,
        grid: str | None,
        version: str | None,
        pid: str | None,
        filename: str,
        rel_path: str | None,
        size_bytes: int | None,
        sha256: str | None,
        tracking_id: str | None,
    ) -> None:
        key = ds_id or f"{project}.{source_id or 'unknown'}.{filename}"
        ver = _dataset_version_from_id(ds_id, version)
        rec = by_ds.setdefault(
            key,
            {
                "dataset_id": ds_id,
                "project": project,
                "source_id": source_id,
                "experiment_id": experiment_id,
                "variable_id": variable_id,
                "member": member,
                "grid": grid,
                "version": ver,
                "pid": pid,
                "handle_url": _pid_url(pid),
                "files": [],
            },
        )
        if not rec["pid"] and pid:
            rec["pid"] = pid
            rec["handle_url"] = _pid_url(pid)
        if not rec["version"] and ver:
            rec["version"] = ver
        rec["files"].append(
            {
                "filename": filename,
                "rel_path": rel_path,
                "size_bytes": size_bytes,
                "sha256": sha256.lower() if sha256 else None,
                "tracking_id": tracking_id,
            }
        )

    if isinstance(target, m.DownloadPlan):
        layout = target.layout
        root = Path(target.output_dir).expanduser().resolve()
        for f in target.files:
            p = Path(f.dest_path)
            rel = (
                p.relative_to(root).as_posix()
                if p.is_absolute() and p.is_relative_to(root)
                else f.filename
            )
            _add(
                ds_id=f.dataset_id,
                project=f.project,
                source_id=f.source_id,
                experiment_id=f.experiment_id,
                variable_id=f.variable_id,
                member=f.member,
                grid=f.grid,
                version=f.dataset_version,
                pid=f.pid,
                filename=f.filename,
                rel_path=rel,
                size_bytes=f.size_bytes,
                sha256=f.sha256,
                tracking_id=f.tracking_id,
            )
    else:
        p = Path(target).expanduser().resolve()
        if p.is_file() and p.name != "manifest.json":
            doc = json.loads(p.read_text(encoding="utf-8"))
            if (
                isinstance(doc, dict)
                and doc.get("schema_version") == _LOCK_SCHEMA_VERSION
                and isinstance(doc.get("datasets"), list)
            ):
                verified = load_lockfile(p)
                return str(verified.get("layout") or "compact"), list(verified["datasets"])
            if isinstance(doc, dict):
                plan_doc = (
                    doc["plan"]
                    if "plan_id" in doc and isinstance(doc.get("plan"), dict)
                    else doc
                )
                if isinstance(plan_doc.get("files"), list):
                    return _normalize_lock_entries(m.DownloadPlan.model_validate(plan_doc))
        _, entries = load_manifest(p)
        for mkey, meta in entries.items():
            fn = str(meta.get("filename") or Path(mkey).name)
            rel = mkey if not Path(mkey).is_absolute() else fn
            proj = str(meta.get("project") or "cmip6")
            if proj not in ("cmip7", "cmip6"):
                proj = "cmip6"
            sz_raw = meta.get("size_bytes")
            sz = (
                int(sz_raw)
                if isinstance(sz_raw, (int, float)) and not isinstance(sz_raw, bool)
                else None
            )
            _add(
                ds_id=str(meta.get("dataset_id") or ""),
                project=proj,
                source_id=str(meta["source_id"]) if meta.get("source_id") else None,
                experiment_id=str(meta["experiment_id"]) if meta.get("experiment_id") else None,
                variable_id=str(meta["variable_id"]) if meta.get("variable_id") else None,
                member=str(meta["member"]) if meta.get("member") else None,
                grid=str(meta["grid"]) if meta.get("grid") else None,
                version=str(meta["dataset_version"]) if meta.get("dataset_version") else None,
                pid=str(meta["pid"]) if meta.get("pid") else None,
                filename=fn,
                rel_path=rel,
                size_bytes=sz,
                sha256=str(meta["sha256"]) if meta.get("sha256") else None,
                tracking_id=str(meta["tracking_id"]) if meta.get("tracking_id") else None,
            )

    datasets = []
    for ds_id in sorted(by_ds):
        rec = by_ds[ds_id]
        rec["files"].sort(key=lambda x: (x["filename"], x.get("sha256") or ""))
        datasets.append(rec)
    return layout, datasets


def _lock_digest(schema_version: int, layout: str, datasets: list[dict[str, Any]]) -> str:
    canonical = json.dumps(
        {"schema_version": schema_version, "layout": layout, "datasets": datasets},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def export_lockfile(
    target: str | Path | m.DownloadPlan,
    *,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Create a deterministic, portable cmipget.lock payload from a manifest or plan."""
    layout, datasets = _normalize_lock_entries(target)
    lock_sha = _lock_digest(_LOCK_SCHEMA_VERSION, layout, datasets)
    total_files = sum(len(d["files"]) for d in datasets)
    total_bytes = sum(
        int(f["size_bytes"] or 0) for d in datasets for f in d["files"]
    )
    payload: dict[str, Any] = {
        "schema_version": _LOCK_SCHEMA_VERSION,
        "generator": "cmipget",
        "cmipget_version": m.__version__,
        "layout": layout,
        "lock_sha256": lock_sha,
        "total_datasets": len(datasets),
        "total_files": total_files,
        "total_bytes": total_bytes,
        "datasets": datasets,
    }
    if output_path is not None:
        out = Path(output_path).expanduser()
        _atomic_write_json(out, json.dumps(payload, indent=2, sort_keys=False) + "\n")
    return payload


def build_citations(target: str | Path | m.DownloadPlan) -> dict[str, Any]:
    """Build structured dataset & software citations from a manifest, lockfile, or plan."""
    lock = export_lockfile(target)
    refs = []
    for ds in lock["datasets"]:
        files = ds["files"]
        refs.append(
            {
                "dataset_id": ds["dataset_id"],
                "project": ds["project"].upper(),
                "source_id": ds.get("source_id") or "",
                "experiment_id": ds.get("experiment_id") or "",
                "variable_id": ds.get("variable_id") or "",
                "member": ds.get("member") or "",
                "grid": ds.get("grid") or "",
                "version": ds.get("version") or "",
                "pid": ds.get("pid") or "",
                "handle_url": ds.get("handle_url") or "",
                "files": len(files),
                "total_bytes": sum(int(f["size_bytes"] or 0) for f in files),
            }
        )
    return {
        "lock_sha256": lock["lock_sha256"],
        "total_datasets": len(refs),
        "total_files": lock["total_files"],
        "total_bytes": lock["total_bytes"],
        "software": {
            "name": "cmipget",
            "version": m.__version__,
            "doi": "10.5281/zenodo.24618867",
            "citation": _CMIPGET_TEXT,
            "bibtex": _CMIPGET_BIBTEX,
        },
        "datasets": refs,
    }


def _bib_key(ds: dict[str, Any], seen: set[str]) -> str:
    parts = [
        ds.get("project") or "cmip",
        ds.get("source_id") or "model",
        ds.get("experiment_id") or "exp",
        ds.get("variable_id") or "var",
        ds.get("version") or "",
    ]
    base = _KEY_CLEAN_RE.sub("_", "_".join(p for p in parts if p)).strip("_").lower() or "cmip_ds"
    cand, n = base, 2
    while cand in seen:
        cand, n = f"{base}_{n}", n + 1
    seen.add(cand)
    return cand


def _bib_escape(text: str) -> str:
    return text.replace("\\", "\\textbackslash{}").replace("{", "\\{").replace("}", "\\}")


def render_citations(data: dict[str, Any], fmt: CiteFormat = "markdown") -> str:
    """Render citation records as markdown, bibtex, csv, or json."""
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if fmt == "csv":
        buf = io.StringIO(newline="")
        w = csv.writer(buf)
        cols = (
            "project", "source_id", "experiment_id", "variable_id",
            "member", "grid", "version", "dataset_id", "pid", "handle_url", "files", "total_bytes",
        )
        w.writerow(cols)
        for ds in data["datasets"]:
            row = []
            for c in cols:
                v = ds.get(c, "")
                if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")):
                    v = "'" + v
                row.append(v)
            w.writerow(row)
        return buf.getvalue()
    if fmt == "bibtex":
        seen: set[str] = {"cmipget"}
        blocks = [_CMIPGET_BIBTEX]
        for ds in data["datasets"]:
            key = _bib_key(ds, seen)
            title = " ".join(
                p
                for p in (
                    ds.get("project"),
                    ds.get("source_id"),
                    ds.get("experiment_id"),
                    ds.get("variable_id"),
                    ds.get("member"),
                )
                if p
            ) or ds.get("dataset_id") or "CMIP Dataset"
            lines = [
                f"@misc{{{key},",
                f"  title        = {{{{{_bib_escape(title)}}}}},",
                f"  note         = {{ESGF Dataset ID: {_bib_escape(ds.get('dataset_id') or '')}"
                + (f", Version: {_bib_escape(ds['version'])}" if ds.get("version") else "")
                + "},",
            ]
            if ds.get("handle_url"):
                lines.append(f"  howpublished = {{\\url{{{ds['handle_url']}}}}},")
                lines.append(f"  url          = {{{ds['handle_url']}}},")
            lines.append("}")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks) + "\n"

    # Markdown table for paper Data Availability section
    lines = [
        "# Data & Software Citations",
        "",
        f"Lock digest: `{data['lock_sha256']}` · "
        f"{data['total_datasets']} dataset(s) · {data['total_files']} file(s)",
        "",
        "## Datasets",
        "",
        "| Project | Model | Experiment | Variable | Member | Grid | Version | Dataset ID / PID |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for ds in data["datasets"]:
        ref = ds["dataset_id"] or "—"
        if ds.get("handle_url"):
            ref = f"[{ref}]({ds['handle_url']})"
        elif ds.get("pid"):
            ref = f"{ref} (`{ds['pid']}`)"
        cells = [
            ds.get("project") or "—",
            ds.get("source_id") or "—",
            ds.get("experiment_id") or "—",
            ds.get("variable_id") or "—",
            ds.get("member") or "—",
            ds.get("grid") or "—",
            ds.get("version") or "—",
            ref,
        ]
        lines.append("| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |")
    lines.extend([
        "",
        "## Software",
        "",
        f"> {data['software']['citation']}",
        "",
        "```bibtex",
        data["software"]["bibtex"],
        "```",
        "",
    ])
    return "\n".join(lines)


def load_lockfile(lock_path: str | Path) -> dict[str, Any]:
    p = Path(lock_path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Lockfile not found: {p}")
    doc = json.loads(p.read_text(encoding="utf-8"))
    if (
        not isinstance(doc, dict)
        or doc.get("schema_version") != _LOCK_SCHEMA_VERSION
        or not isinstance(doc.get("datasets"), list)
    ):
        raise ValueError(f"Invalid cmipget lockfile format: {p}")
    layout = doc.get("layout")
    if layout not in ("compact", "drs", "flat"):
        raise ValueError(f"Invalid layout in cmipget lockfile: {layout!r}")
    expected_sha = doc.get("lock_sha256")
    if not isinstance(expected_sha, str) or not expected_sha.strip():
        raise ValueError(f"Lockfile missing lock_sha256: {p}")
    actual = _lock_digest(_LOCK_SCHEMA_VERSION, layout, doc["datasets"])
    if actual != expected_sha.strip().lower():
        raise ValueError(f"Lockfile integrity check failed (lock_sha256 mismatch): {p}")
    return doc


async def reproduce_from_lockfile(
    lock_path: str | Path,
    output_dir: str | Path,
    *,
    stac_client: ESGFStacClient,
    layout: m.Layout | None = None,
    max_total_gb: float | None = 10.0,
    verify_existing: bool = True,
    mirrors: list[MirrorRule] | None = None,
    local_roots: list[Path] | None = None,
    allow_retracted: bool = False,
) -> m.DownloadPlan:
    """Resolve live ESGF STAC/Solr replicas for every pinned dataset/file in a cmipget.lock."""
    doc = load_lockfile(lock_path)
    eff_layout: m.Layout = layout or (
        doc["layout"] if doc.get("layout") in ("compact", "drs", "flat") else "compact"
    )
    notices: list[str] = []
    datasets: list[m.DatasetRecord] = []
    projects: set[str] = set()

    for entry in doc["datasets"]:
        ds_id = str(entry.get("dataset_id") or "")
        raw_proj = str(entry.get("project", "")).lower()
        proj: m.SingleProject = "cmip7" if raw_proj == "cmip7" else "cmip6"
        projects.add(proj)
        pid = entry.get("pid")
        locked_files = entry.get("files") or []
        live_by_name: dict[str, list[m.FileAsset]] = {}
        retracted = False
        superseded = False

        if ds_id and not ds_id.startswith("adopted."):
            enc = quote(ds_id, safe="")
            for node, base, col in stac_client._iter_nodes(proj):
                try:
                    feat = await stac_client._request_json(
                        "GET", f"{base}/collections/{col}/items/{enc}"
                    )
                except Exception:
                    continue
                raw_props = feat.get("properties")
                props = raw_props if isinstance(raw_props, dict) else {}
                if props.get("retracted") is True:
                    retracted = True
                    if not allow_retracted:
                        break
                if props.get("latest") is False:
                    superseded = True
                rec = parse_stac_feature(feat, proj, node)
                for fa in rec.files:
                    live_by_name.setdefault(fa.filename, []).append(fa)

        if retracted and not allow_retracted:
            notices.append(
                f"Skipped RETRACTED locked dataset {ds_id} "
                "(pass allow_retracted=True to force reproduction)."
            )
            continue
        if superseded:
            notices.append(
                f"Locked dataset {ds_id} has been superseded on ESGF; "
                "pinning exact locked version from lockfile."
            )

        assets: list[m.FileAsset] = []
        for lf in locked_files:
            fn = str(lf.get("filename") or "")
            if not is_safe_nc_name(fn):
                raise ValueError(f"Unsafe filename in lockfile: {fn!r}")
            exp_sha = str(lf["sha256"]).lower() if lf.get("sha256") else None
            raw_sz = lf.get("size_bytes")
            if raw_sz is None:
                exp_sz: int | None = None
            elif isinstance(raw_sz, bool) or not isinstance(raw_sz, int) or raw_sz < 0:
                raise ValueError(f"Invalid size_bytes in lockfile for {fn!r}: {raw_sz!r}")
            else:
                exp_sz = raw_sz
            tid = str(lf["tracking_id"]) if lf.get("tracking_id") else None
            rel = safe_rel_path(str(lf["rel_path"])) if lf.get("rel_path") else None
            lp = rel.as_posix() if rel and rel.name == fn else None

            urls: list[str] = []
            unconfirmed_urls: list[str] = []
            confirmed_lp: str | None = None
            unconfirmed_lp: str | None = None
            seen_u: set[str] = set()
            seen_un: set[str] = set()
            resolved_source: m.AssetSource = "stac"
            has_lock_meta = exp_sha is not None or exp_sz is not None
            had_conflict = False
            for live in live_by_name.get(fn, ()):
                sha_conflict = bool(exp_sha and live.sha256 and live.sha256.lower() != exp_sha)
                sz_conflict = bool(
                    exp_sz is not None and live.size_bytes is not None and live.size_bytes != exp_sz
                )
                sha_confirmed = not exp_sha or (
                    live.sha256 is not None and live.sha256.lower() == exp_sha
                )
                sz_confirmed = exp_sz is None or (
                    live.size_bytes is not None and live.size_bytes == exp_sz
                )
                if has_lock_meta and sha_confirmed and sz_confirmed:
                    for u in (live.href, *live.alternate_urls):
                        if u not in seen_u:
                            seen_u.add(u)
                            urls.append(u)
                    confirmed_lp = confirmed_lp or live.local_path
                elif not sha_conflict and not sz_conflict:
                    for u in (live.href, *live.alternate_urls):
                        if u not in seen_un:
                            seen_un.add(u)
                            unconfirmed_urls.append(u)
                    unconfirmed_lp = unconfirmed_lp or live.local_path
                else:
                    had_conflict = True
            if had_conflict and not urls:
                notices.append(
                    f"Live STAC asset {fn} in {ds_id} did not match locked SHA-256/size; "
                    "searching alternate replicas."
                )

            if not urls and proj == "cmip6" and (exp_sha or tid):
                urls = await lookup_solr_replicas(
                    fn,
                    expected_sha256=exp_sha,
                    expected_tracking_id=tid,
                    proxy=stac_client.proxy,
                    http_client=stac_client._get_client(),
                )
                if urls:
                    resolved_source = "solr"
            if not urls and ds_id and not ds_id.startswith("adopted."):
                urls = await stac_client.lookup_replica_urls(
                    proj,
                    ds_id,
                    fn,
                    pid=pid,
                    expected_sha256=exp_sha,
                    expected_size=exp_sz,
                    require_confirmed=True,
                )
            if urls:
                lp = lp or confirmed_lp
            else:
                cand_unconfirmed = list(unconfirmed_urls)
                if not cand_unconfirmed and ds_id and not ds_id.startswith("adopted."):
                    cand_unconfirmed = await stac_client.lookup_replica_urls(
                        proj,
                        ds_id,
                        fn,
                        pid=pid,
                        expected_sha256=exp_sha,
                        expected_size=exp_sz,
                        require_confirmed=False,
                    )
                if cand_unconfirmed:
                    urls = cand_unconfirmed
                    lp = lp or unconfirmed_lp
                    tail = (
                        "locked SHA-256 will be verified on disk"
                        if exp_sha
                        else "no locked SHA-256 available"
                    )
                    notices.append(
                        f"Live STAC asset {fn} in {ds_id} could not be confirmed against "
                        "locked checksum/size metadata; "
                        f"using it as last-resort candidate ({tail})."
                    )
            if not urls:
                notices.append(
                    f"No live ESGF replica found matching locked {fn} (sha256={exp_sha or 'none'})."
                )
                continue
            assets.append(
                m.FileAsset(
                    filename=fn,
                    href=urls[0],
                    alternate_urls=urls[1:],
                    size_bytes=exp_sz,
                    sha256=exp_sha,
                    local_path=lp,
                    tracking_id=tid,
                    source=resolved_source,
                )
            )
        if assets:
            datasets.append(
                m.DatasetRecord(
                    id=ds_id or f"locked.{proj}",
                    project=proj,
                    source_id=entry.get("source_id"),
                    experiment_id=entry.get("experiment_id"),
                    variable_id=entry.get("variable_id"),
                    variant_label=entry.get("member"),
                    grid_label=entry.get("grid"),
                    version=entry.get("version"),
                    pid=pid,
                    files=assets,
                )
            )

    q_proj: m.Project = "all"
    if len(projects) == 1:
        only = next(iter(projects))
        q_proj = "cmip7" if only == "cmip7" else "cmip6"
    q = m.Query(project=q_proj, limit=max(len(datasets), 1))
    sr = m.SearchResult(
        query=q,
        total_matched=len(datasets),
        returned=len(datasets),
        datasets=datasets,
        notices=notices,
    )
    return build_plan(
        q,
        sr,
        output_dir,
        layout=eff_layout,
        max_total_gb=max_total_gb,
        verify_existing=verify_existing,
        mirrors=mirrors,
        local_roots=local_roots,
    )
