from __future__ import annotations

import inspect
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

from cmipget import models as m
from cmipget.core.filesystem import writer_lock
from cmipget.core.security import is_safe_http_url
from cmipget.output.postprocess import FileValidator, resolve_validator
from cmipget.planning.layout import _safe_filename
from cmipget.planning.planner import build_plan, plan_totals
from cmipget.transfer.mirrors import MirrorRule, load_local_roots
from cmipget.validation.checksum import compute_sha256
from cmipget.validation.manifest import (
    _CMIP7_FN_RE,
    _CMIP_FN_RE,
    _SHA256_RE,
    load_manifest,
    write_manifest,
)

_FAILS = ("missing", "size_mismatch", "checksum_mismatch", "corrupt")
def _safe_hash(p: Path) -> str | None:
    try:
        return compute_sha256(p)
    except OSError:
        return None
def _hash_files(paths: list[Path]) -> dict[Path, str | None]:
    unique = list(dict.fromkeys(paths))
    if len(unique) < 2:
        return {p: _safe_hash(p) for p in unique}
    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
        return dict(zip(unique, pool.map(_safe_hash, unique), strict=True))
def _cmip_meta(fn: str):
    if hit7 := _CMIP7_FN_RE.match(fn):
        var, _brand, _freq, _reg, grid, src, exp, mem = hit7.groups()
        return var, None, src, exp, mem, grid
    hit = _CMIP_FN_RE.match(fn)
    return hit.groups() if hit else (fn[:-3].split("_")[0], None, None, None, None, None)
def _skip_result(pf: m.PlannedFile, sha256_verified: bool) -> m.FileDownloadResult:
    lp = pf.local_source_path
    return m.FileDownloadResult(
        filename=pf.filename, dest_path=lp or pf.dest_path, planned_dest_path=pf.dest_path,
        status="skipped", size_bytes=pf.size_bytes, sha256=pf.sha256,
        sha256_verified=sha256_verified, source="local_pool" if lp else "local_reuse",
        url_used=Path(lp).as_uri() if lp else None,
    )
def verify_manifest(
    target: str | Path, *, local_roots: list[str] | None = None,
    validator: FileValidator | None = None, validate_netcdf: bool = False,
    validate_cmd: str | None = None, size_only: bool = False,
) -> m.VerifyReport:
    val = resolve_validator(
        validator=validator, validate_netcdf=validate_netcdf, validate_cmd=validate_cmd
    )
    mp, files_map = load_manifest(target)
    root = mp.parent.resolve()
    allowed = [root, *load_local_roots(local_roots)]
    rows, to_hash, results = [], [], []
    hint = " (reused from local pool; pass --local-root or set CMIPGET_LOCAL_ROOTS)"
    for dest_str, meta in files_map.items():
        dest = (Path(dest_str) if Path(dest_str).is_absolute() else (root / dest_str)).resolve()
        if not any(dest.is_relative_to(ar) for ar in allowed):
            suf = hint if meta.get("source") == "local_pool" else ""
            raise ValueError(f"Manifest path escapes output directory: {dest_str}{suf}")
        exp_sz = meta.get("size_bytes")
        pre = (
            "missing" if not dest.is_file() else
            "size_mismatch" if exp_sz is not None and dest.stat().st_size != int(exp_sz) else None
        )
        if pre is None and not size_only and meta.get("sha256"):
            to_hash.append(dest)
        rows.append((dest_str, meta, dest, pre))
    digests = _hash_files(to_hash)
    for dest_str, meta, dest, status in rows:
        exp_sz, exp_sha = meta.get("size_bytes"), meta.get("sha256")
        actual = rd = detail = None
        if status is None:
            actual = digests[dest] if exp_sha and not size_only else None
            if exp_sha and not size_only and actual is None:
                status = "missing"
            elif actual and actual != str(exp_sha).lower():
                status = "checksum_mismatch"
            else:
                status = (
                    "size_ok" if size_only and exp_sz is not None
                    else ("ok" if actual else "no_checksum")
                )
                rd = "unavailable" if meta.get("readability") == "unavailable" else None
                if val is not None:
                    vid = str(meta["variable_id"]) if meta.get("variable_id") is not None else None
                    vres = val(dest, vid)
                    if inspect.isawaitable(vres):
                        if inspect.iscoroutine(vres):
                            vres.close()
                        raise TypeError("Async validator cannot be used in verify_manifest().")
                    rd, detail = vres.status, vres.detail
                    status = "corrupt" if rd == "corrupt" else status
        results.append(m.VerifyFileResult(
            filename=str(meta.get("filename") or dest.name), dest_path=dest_str, status=status,
            expected_sha256=exp_sha, actual_sha256=actual, readability=rd, detail=detail,
            source=str(meta["source"]) if meta.get("source") is not None else None,
        ))
    cnt = Counter(r.status for r in results)
    return m.VerifyReport(
        no_checksum=cnt["no_checksum"], size_ok=cnt["size_ok"], ok=cnt["ok"],
        checks_pending=sum(r.readability == "unavailable" for r in results),
        manifest_path=str(mp), total=len(results), failed=sum(cnt[k] for k in _FAILS),
        results=results,
    )
def _parse_urls(urls_file: str | Path, project: m.SingleProject):
    uf = Path(urls_file).expanduser().resolve()
    if not uf.is_file():
        raise FileNotFoundError(f"URL list file not found: {uf}")
    rows: list[list] = []
    for raw in uf.read_text(encoding="utf-8").splitlines():
        if not (s := raw.strip()) or s.startswith("#"):
            continue
        if raw != raw.lstrip() and rows:
            if s.startswith("out="):
                rows[-1][1] = _safe_filename(s[4:].strip())
            elif s.startswith(("checksum=sha-256=", "checksum=sha256=")):
                if _SHA256_RE.fullmatch(h := s.split("=", 2)[2].strip().lower()):
                    rows[-1][2] = h
        elif urls := [u.strip() for u in s.split("\t") if u.strip()]:
            rows.append([urls, None, None])
    datasets, pre_dirty = [], 0
    for urls, fn_opt, sha in rows:
        safe_urls = [u for u in urls if is_safe_http_url(u, allow_private=False)]
        if not safe_urls:
            pre_dirty += len(urls)
            continue
        raw_fn = fn_opt or Path(urlparse(safe_urls[0]).path).name
        if not raw_fn or not str(raw_fn).endswith(".nc"):
            pre_dirty += len(urls)
            continue
        fn = _safe_filename(str(raw_fn))
        var, tbl, src, exp, mem, grid = _cmip_meta(fn)
        asset = m.FileAsset(
            filename=fn, href=safe_urls[0], alternate_urls=safe_urls[1:], sha256=sha
        )
        datasets.append(m.DatasetRecord(
            id=f"adopted.{project}.{fn}", project=project, variable_id=var, table_id=tbl,
            source_id=src, experiment_id=exp, variant_label=mem, grid_label=grid,
            files=[asset],
        ))
    return datasets, pre_dirty
def adopt_directory(
    output_dir: str | Path, *, urls_file: str | Path | None = None,
    project: m.SingleProject = "cmip6", layout: m.Layout = "compact",
    local_roots: list[str] | None = None, mirror_rules: list[MirrorRule] | None = None,
    compute_checksums: bool = False,
) -> m.DownloadPlan:
    raw_out = Path(output_dir).expanduser()
    if raw_out.is_symlink():
        raise ValueError(f"Refusing symlink output_dir: {output_dir}")
    root = raw_out.resolve()
    try:
        with writer_lock(root):
            existing: dict[str, list[Path]] = {}
            for dp, dns, fns in os.walk(root, followlinks=False) if root.exists() else ():
                dns[:] = [d for d in dns if not d.startswith(".")]
                for fn in fns:
                    p = Path(dp) / fn
                    if (not fn.startswith(".") and fn.endswith(".nc") and ".part" not in fn
                            and not p.is_symlink() and p.is_file()
                            and (r := p.resolve()).is_relative_to(root)):
                        existing.setdefault(fn, []).append(r)
            datasets, pre_dirty = _parse_urls(urls_file, project) if urls_file else ([], 0)
            q = m.Query(project=project, limit=max(len(datasets), 1))
            sr = m.SearchResult(
                query=q, total_matched=len(datasets), returned=len(datasets), datasets=datasets
            )
            plan = build_plan(
                q, sr, root, layout=layout, mirrors=mirror_rules,
                local_roots=load_local_roots(local_roots),
            )
            cands: dict[str, tuple[Path, int]] = {}
            to_hash: list[Path] = []
            for pf in plan.files:
                hits = existing.get(pf.filename, [])
                if len(hits) > 1:
                    rel = ", ".join(sorted(str(f.relative_to(root)) for f in hits))
                    raise ValueError(f"Ambiguous URL target {pf.filename}: {rel}")
                if pf.status == "download" and hits:
                    loc, sz = hits[0], hits[0].stat().st_size
                    cands[pf.dest_path] = (loc, sz)
                    if (pf.sha256 and (pf.size_bytes is None or sz == pf.size_bytes)) or (
                        not pf.sha256 and sz > 0 and compute_checksums
                    ):
                        to_hash.append(loc)
            seen = {loc for loc, _ in cands.values()} | {
                Path(pf.dest_path).resolve() for pf in plan.files if pf.status == "skip_verified"
            }
            orphans = [p for p in sorted(p for g in existing.values() for p in g) if p not in seen]
            digests = _hash_files(to_hash + (orphans if compute_checksums else []))
            listed_digests, skipped = set(), []
            for pf in plan.files:
                listed = bool(pf.sha256)
                if hit := cands.get(pf.dest_path):
                    loc, sz = hit
                    if (pf.sha256 and (pf.size_bytes is None or sz == pf.size_bytes)
                            and digests[loc] == pf.sha256.lower()) or (not pf.sha256 and sz > 0):
                        pf.status, pf.dest_path, pf.size_bytes = "skip_verified", str(loc), sz
                        if compute_checksums and not pf.sha256:
                            pf.sha256 = digests[loc]
                if pf.status in ("skip_verified", "skip_local"):
                    if listed:
                        listed_digests.add(pf.dest_path)
                    skipped.append(_skip_result(pf, listed))
            for loc in orphans:
                fn, (var, _, src, exp, _, _) = loc.name, _cmip_meta(loc.name)
                pf = m.PlannedFile(
                    dataset_id=f"adopted.{project}.{fn}", project=project, variable_id=var,
                    source_id=src, experiment_id=exp, filename=fn, dest_path=str(loc), urls=[],
                    size_bytes=loc.stat().st_size, source="local_pool", local_source_path=str(loc),
                    sha256=digests[loc] if compute_checksums else None, status="skip_verified",
                )
                plan.files.append(pf)
                skipped.append(_skip_result(pf, False))
            totals = plan_totals(plan.files, plan.free_disk_bytes, plan.max_total_gb, plan.notices)
            plan = plan.model_copy(update=totals)
            if pre_dirty:
                plan.notices.append(
                    f"Filtered {pre_dirty} non-NetCDF/directory URL(s) from URL list."
                )
            if skipped:
                write_manifest(root, plan, skipped, adopted_digests=listed_digests)
            return plan
    except BlockingIOError as exc:
        raise ValueError("Output directory is busy. Retry adoption after the transfer.") from exc
