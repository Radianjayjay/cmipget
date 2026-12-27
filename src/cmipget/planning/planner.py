from __future__ import annotations

import hashlib
import json
import math
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any

from cmipget import models as m
from cmipget.core.filesystem import file_lock, regular_file_identity
from cmipget.core.security import is_loopback_host, origin_str, sanitize_download_urls, url_origin
from cmipget.core.space import _free_disk_bytes, _transfer_limits
from cmipget.core.storage import _atomic_write_json, default_jobs_dir
from cmipget.discovery.semantics import file_overlaps_years
from cmipget.planning.layout import _compact_relpath, resolve_dest_path
from cmipget.transfer.mirrors import MirrorRule, expand_mirror_urls, find_in_local_roots
from cmipget.validation.checksum import compute_sha256

_UNK_NOTICE = (
    " planned file(s) have unknown size_bytes "
    "(excluded from byte totals, confirmation required when a limit is set)."
)
_VERIFIED_LOCK = threading.Lock()
_VERIFIED_CACHE: dict[tuple[str, int, int, int, int, int], str] = {}
def _stat_sig(p: Path | str):
    return regular_file_identity(p)
def _mark(pf, p: Path, sig: tuple[int, ...], ver: Any, is_pool: bool) -> None:
    pf.status, pf._verified = ("skip_local" if is_pool else "skip_verified"), ver
    if is_pool:
        pf.local_source_path, pf.source, pf.size_bytes = str(p), "local_pool", sig[2]
    elif pf.size_bytes is None:
        pf.size_bytes = sig[2]
def _safe_sha(p: Path) -> str | None:
    with suppress(OSError):
        return compute_sha256(p)
    return None
def _verify_existing(entries, root: Path, verify: bool, roots: list[Path] | None) -> None:
    cp, disk, dirty = None, None, False
    for is_pool in ((False, True) if roots else (False,)):
        cold = []
        for pf, ds, lp, dest in entries:
            if pf.status != "download":
                continue
            p = (find_in_local_roots(
                roots, filename=pf.filename, local_path=lp,
                compact_relpath=_compact_relpath(ds, pf.filename),
            ) if is_pool and roots else dest)
            if not p or not (sig := _stat_sig(ps := str(p) if is_pool else pf.dest_path)):
                continue
            if pf.size_bytes is not None and sig[2] != pf.size_bytes:
                continue
            if not (verify and pf.sha256):
                if pf.size_bytes is not None:
                    _mark(pf, p, sig, None, is_pool)
                continue
            exp = pf.sha256.lower()
            with _VERIFIED_LOCK:
                hit = _VERIFIED_CACHE.get(ck := (ps, *sig)) == exp
            if hit:
                _mark(pf, p, sig, (p, pf.sha256, *sig), is_pool)
                continue
            if disk is None:
                h = hashlib.sha256(str(root).encode()).hexdigest()
                cp, disk = default_jobs_dir() / ".transfers" / h / "verified_stats.json", {}
                with suppress(OSError, ValueError):
                    if isinstance(raw := json.loads(cp.read_text("utf-8")), dict):
                        disk = raw
            r = disk.get(ps)
            if isinstance(r, list) and len(r) == 6 and tuple(r[:5]) == sig and r[5] == exp:
                with _VERIFIED_LOCK:
                    _VERIFIED_CACHE[ck] = exp
                _mark(pf, p, sig, (p, pf.sha256, *sig), is_pool)
            else:
                cold.append((pf, p, sig, exp))
        if not cold:
            continue
        if len(cold) >= 2:
            with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as ex:
                digests = list(ex.map(_safe_sha, (c[1] for c in cold)))
        else:
            digests = [_safe_sha(cold[0][1])]
        with _VERIFIED_LOCK:
            if len(_VERIFIED_CACHE) > 50_000:
                _VERIFIED_CACHE.clear()
        for (pf, p, sig, exp), actual in zip(cold, digests, strict=True):
            if actual == exp and _stat_sig(p) == sig:
                with _VERIFIED_LOCK:
                    _VERIFIED_CACHE[(str(p), *sig)] = exp
                disk[str(p)], dirty = [*sig, exp], True  # type: ignore[index]
                _mark(pf, p, sig, (p, pf.sha256, *sig), is_pool)
    if dirty and disk is not None and cp is not None:
        with suppress(OSError):
            cp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with file_lock(cp.parent / ".verified_stats.lock"):
                merged = {}
                with suppress(OSError, ValueError):
                    if isinstance(cur := json.loads(cp.read_text("utf-8")), dict):
                        merged = cur
                merged.update(disk)
                if len(merged) > 50_000:
                    merged = dict(list(merged.items())[-50_000:])
                _atomic_write_json(cp, json.dumps(merged), mode=0o600)
def _merge_duplicate_asset(ex, facets, ds, a, urls, notices) -> bool:
    ex_sha, as_sha = (s.lower() if s else None for s in (ex.sha256, a.sha256))
    extra = (ds.table_id, ds.branding_suffix, ds.frequency, ds.region)
    pairs = (
        (ex.size_bytes, a.size_bytes), (ex.dataset_version, ds.version), (ex.project, ds.project),
        (ex.member, ds.variant_label), (ex.grid, ds.grid_label), (ex.source_id, ds.source_id),
        (ex.variable_id, ds.variable_id), (ex.experiment_id, ds.experiment_id),
        (ex.tracking_id, a.tracking_id), *zip(facets, extra, strict=True),
    )
    id_diff = (
        bool(ex.dataset_id and ds.id and ex.dataset_id != ds.id)
        and not (ex_sha and ex_sha == as_sha)
        and not (ex_sha is None and as_sha)
    )
    if id_diff or any(x not in (None, "") and y not in (None, "") and x != y for x, y in pairs):
        reason = "size or identity mismatch"
    elif ex_sha and as_sha and ex_sha != as_sha:
        reason = f"SHA-256 mismatch: {ex_sha[:12]} vs {as_sha[:12]}"
    else:
        known = set(ex.urls)
        ex.urls.extend(u for u in urls if u not in known)
        for i, v in enumerate(extra):
            if facets[i] is None and v is not None:
                facets[i] = v
        for k, v in (("sha256", a.sha256), ("size_bytes", a.size_bytes),
                     ("tracking_id", a.tracking_id), ("pid", ds.pid)):
            if getattr(ex, k) is None and v is not None:
                setattr(ex, k, v)
        if ex.source != "stac" and a.source == "stac":
            ex.source = "stac"
        return True
    notices.append(f"Skipped conflicting duplicate target {ex.filename} ({reason}).")
    return False
def plan_totals(files: list[m.PlannedFile], free: int, max_gb: float | None, notices: list[str]):
    dl = [f for f in files if f.status == "download"]
    rem, unk = sum(f.size_bytes or 0 for f in dl), sum(f.size_bytes is None for f in dl)
    disk_ok, exceeds = _transfer_limits(free, rem, max_gb, bool(unk), len(dl))
    cur = [n for n in notices if not n.endswith(_UNK_NOTICE)]
    cur += [f"{unk}{_UNK_NOTICE}"] if unk else []
    return dict(
        total_files=len(files), files_to_download=len(dl), files_skipped=len(files) - len(dl),
        files_reused_local=sum(f.status == "skip_local" for f in files), free_disk_bytes=free,
        total_bytes=sum(f.size_bytes or 0 for f in files), bytes_to_download=rem,
        disk_ok=disk_ok, exceeds_limit=exceeds, max_total_gb=max_gb, notices=cur,
    )
def build_plan(
    query: m.Query, search_result: m.SearchResult, output_dir: str | Path, *,
    layout: m.Layout = "compact", max_total_gb: float | None = None, verify_existing: bool = True,
    mirrors: list[MirrorRule] | None = None, local_roots: list[Path] | None = None,
) -> m.DownloadPlan:
    if max_total_gb is not None and (not math.isfinite(max_total_gb) or max_total_gb < 0):
        raise ValueError(f"max_total_gb must be finite and >= 0, got {max_total_gb}")
    out_path, yr_range = Path(output_dir).expanduser().resolve(), m.parse_year_range(query.years)
    entries, by_dest, checked_dirs = [], {}, {out_path}
    globus, kerchunk = {}, {}
    notices, dropped_n = list(search_result.notices), 0
    mirror_origins = list(
        dict.fromkeys(
            o
            for r in (mirrors or ())
            for raw in (r.base_url, r.replace_prefix)
            if raw and (o := origin_str(raw)) is not None
        )
    )
    allowed_m = set(mirror_origins)
    for ds in search_result.datasets:
        matched = False
        for a in ds.files:
            span = (a.start_year, a.end_year) if None not in (a.start_year, a.end_year) else None
            if not file_overlaps_years(span, yr_range):
                continue
            matched = True
            dest = resolve_dest_path(out_path, layout, ds, a, checked_dirs=checked_dirs)
            raw = list(dict.fromkeys([a.href, *a.alternate_urls])) if a.alternate_urls else [a.href]
            exp = expand_mirror_urls(raw, a.local_path, mirrors) if mirrors else raw
            urls, dropped = [], []
            for u in exp:
                ou = origin_str(u) if isinstance(u, str) else None
                uo = url_origin(u) if isinstance(u, str) else None
                is_mirror = bool(ou and ou in allowed_m)
                allow_p = bool(is_mirror or (uo is not None and is_loopback_host(uo[1])))
                c, d = sanitize_download_urls(
                    [u], filename=dest.name, allow_private=allow_p, upgrade_http=not is_mirror
                )
                urls.extend(x for x in c if x not in urls)
                dropped.extend(d)
            dropped_n += len(dropped)
            if (dstr := str(dest)) in by_dest:
                idx, facets = by_dest[dstr]
                pf, pds, plp, pdest = entries[idx]
                if _merge_duplicate_asset(pf, facets, ds, a, urls, notices) and not plp and a.local_path:  # noqa: E501
                    entries[idx] = (pf, pds, a.local_path, pdest)
                continue
            pf = m.PlannedFile(
                dataset_id=ds.id, discovery_node=ds.discovery_node, dataset_version=ds.version,
                member=ds.variant_label, grid=ds.grid_label, project=ds.project,
                source_id=ds.source_id, experiment_id=ds.experiment_id, variable_id=ds.variable_id,
                filename=dest.name, dest_path=dstr, urls=urls, size_bytes=a.size_bytes,
                sha256=a.sha256, tracking_id=a.tracking_id, pid=ds.pid, source=a.source,
            )
            by_dest[dstr] = (len(entries), [ds.table_id, ds.branding_suffix, ds.frequency, ds.region])  # noqa: E501
            entries.append((pf, ds, a.local_path, dest))
        if matched or not ds.files:
            if ds.globus_url:
                globus[ds.globus_url] = None
            if ds.kerchunk_url:
                kerchunk[ds.kerchunk_url] = None
    _verify_existing(entries, out_path, verify_existing, local_roots)
    if dropped_n:
        notices.append(f"Filtered {dropped_n} malformed/dirty candidate URL(s) during planning.")
    planned = [pf for pf, _, _, _ in entries]
    return m.DownloadPlan(
        query=query, output_dir=str(out_path), layout=layout, files=planned,
        **plan_totals(planned, _free_disk_bytes(out_path), max_total_gb, notices),
        warnings=search_result.warnings, hints=search_result.hints,
        globus_urls=list(globus), kerchunk_urls=list(kerchunk),
        allowed_private_origins=mirror_origins,
    )
