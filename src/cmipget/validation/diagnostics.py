from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
from contextlib import suppress
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path

import httpx

from cmipget.core.filesystem import default_cache_dir, fcntl, writer_lock
from cmipget.core.space import _free_disk_bytes, _transfer_limits
from cmipget.core.storage import _atomic_write_json
from cmipget.discovery.nodes import make_client
from cmipget.discovery.solr import DEFAULT_SOLR_ENDPOINTS
from cmipget.discovery.stac import NODES
from cmipget.jobs.manager import list_jobs
from cmipget.models import __version__
from cmipget.planning.approval import saved
from cmipget.transfer.health import HostHealthTracker as _H
from cmipget.transfer.scheduler import _allowed_private_origins

_SOLR_Q = "?type=Dataset&project=CMIP6&format=application%2Fsolr%2Bjson&limit=1"
_THREDDS_FILE_RE = re.compile(r"^(https?://[^/]+)(.*?/thredds)/fileServer/(.+)/[^/]+\.nc$")
_LAYER_MAP = {"stac": "search", "solr": "search", "catalog": "catalog", "data": "file"}


def _health_file() -> Path:
    return default_cache_dir() / "node_health.json"


def _load_last_ok() -> dict[str, str]:
    try:
        raw = json.loads(_health_file().read_text(encoding="utf-8"))
        return {k: str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_last_ok(data: dict[str, str]) -> None:
    with suppress(OSError):
        p = _health_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(p, json.dumps(data, indent=2, sort_keys=True))


async def probe(client, url, kind, size=None):
    layer = _LAYER_MAP.get(kind, kind)
    now = datetime.now(timezone.utc).isoformat()
    res = dict(kind=kind, layer=layer, host=_H._host(url), ok=False, checked_at=now)
    hdrs = {"Range": "bytes=0-0", "Accept-Encoding": "identity"} if kind == "data" else {}
    try:
        async with client.stream("GET", url, headers=hdrs) as r:
            res["http"] = r.status_code
            if not r.is_success:
                return res
            if kind == "data":
                span = r.headers.get("content-range", "")
                res["range"] = r.status_code == 206 and span.startswith("bytes 0-0/")
                if r.status_code == 206 and not res["range"]:
                    return {**res, "error": "invalid_range"}
                if res["range"] and size is not None and span != f"bytes 0-0/{size}":
                    return {**res, "error": "size_mismatch"}
            elif kind == "catalog":
                buf = bytearray()
                async for c in r.aiter_bytes():
                    buf.extend(c)
                    if len(buf) > 2_000_000:
                        raise ValueError("Oversized catalog response")
                if b"<catalog" not in buf[:4096].lower():
                    raise ValueError("Unexpected catalog response")
            else:
                buf = bytearray()
                async for c in r.aiter_bytes():
                    buf.extend(c)
                    if len(buf) > 2_000_000:
                        raise ValueError("Oversized catalogue response")
                body, key = json.loads(buf), ("collections" if kind == "stac" else "response")
                if not isinstance(body, dict) or key not in body:
                    raise ValueError("Unexpected response")
            res["ok"] = True
    except (httpx.HTTPError, ValueError, OSError) as exc:
        res["error"] = "TLS" if "certificate" in str(exc).lower() else type(exc).__name__
    return res


async def doctor(
    path: Path, key: str | None = None, offline: bool = False, *, proxy: str | None = None
):
    plan = saved(key)[0] if key else None
    root = Path(plan.output_dir if plan else path).expanduser().resolve()
    parent = next(p for p in (root, *root.parents) if p.exists())
    writable, busy = True, False
    try:
        with tempfile.TemporaryFile(dir=parent) as f:
            f.write(b"x")
    except OSError:
        writable = False
    if writable and root.is_dir():
        wlock = root / ".cmipget.writer.lock"
        if fcntl is not None:
            if wlock.is_file() and not wlock.is_symlink():
                with suppress(OSError), wlock.open("rb") as fh:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        busy = True
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        else:
            try:
                with writer_lock(root):
                    pass
            except BlockingIOError:
                busy = True
            except (OSError, ValueError):
                pass
    free = _free_disk_bytes(parent)
    unk = bool(plan and any(f.status == "download" and f.size_bytes is None for f in plan.files))
    pending_n = plan.files_to_download if plan else 1
    disk_ok, _ = _transfer_limits(free, plan.bytes_to_download if plan else 0, None, unk, pending_n)
    checks = []
    if not offline:
        hosts: dict[str, tuple[str, str, int | None]] = {}
        catalogs: dict[str, tuple[str, str, int | None]] = {}
        for it in plan.files if plan else ():
            for u in it.urls:
                h = _H._host(u)
                hosts.setdefault(h, (u, "data", it.size_bytes))
                if h not in catalogs and (mt := _THREDDS_FILE_RE.match(u)):
                    o, pfx, dp = mt.groups()
                    catalogs[h] = (f"{o}{pfx}/catalog/{dp}/catalog.xml", "catalog", None)
        eps = [
            *((f"{b}/collections", "stac", None) for b, _ in NODES.values()),
            *((f"{u}{_SOLR_Q}", "solr", None) for u in DEFAULT_SOLR_ENDPOINTS),
            *catalogs.values(),
            *hosts.values(),
        ]
        sem = asyncio.Semaphore(6)
        async with make_client(
            proxy=proxy, timeout=6.0, allowed_private_origins=_allowed_private_origins(plan)
        ) as client:

            async def check(url, kind, size):
                async with sem:
                    try:
                        return await asyncio.wait_for(probe(client, url, kind, size), 10)
                    except asyncio.TimeoutError:
                        return dict(
                            kind=kind,
                            layer=_LAYER_MAP.get(kind, kind),
                            host=_H._host(url),
                            ok=False,
                            error="timeout",
                            checked_at=datetime.now(timezone.utc).isoformat(),
                        )

            checks = await asyncio.gather(*(check(*e) for e in eps))
        last_ok = _load_last_ok()
        changed = False
        for ck in checks:
            k = f"{ck['layer']}:{ck['host']}"
            if ck["ok"]:
                last_ok[k] = ck["checked_at"]
                changed = True
            ck["last_ok_at"] = last_ok.get(k)
        if changed:
            _save_last_ok(last_ok)
    layers = {}
    for layer in ("search", "catalog", "file"):
        items = [c for c in checks if c.get("layer") == layer]
        if items:
            layers[layer] = {
                "ok": sum(1 for c in items if c["ok"]),
                "total": len(items),
                "hosts": [
                    {
                        "host": c["host"],
                        "ok": c["ok"],
                        "http": c.get("http"),
                        "error": c.get("error"),
                        "last_ok_at": c.get("last_ok_at"),
                    }
                    for c in items
                ],
            }
    ok = writable and disk_ok and not busy and all(c["ok"] for c in checks)
    return dict(
        status="ok" if ok else "review",
        version=__version__,
        python=sys.executable,
        module=__file__,
        output_dir=str(root),
        writable=writable,
        disk_ok=disk_ok,
        proxy_configured=any(
            v
            for k, v in os.environ.items()
            if k.lower() in ("http_proxy", "https_proxy", "all_proxy")
        ),
        free_bytes=free,
        writer_busy=busy,
        offline=offline,
        checks=checks,
        layers=layers,
        dependencies={n: bool(find_spec(n)) for n in ("netCDF4", "xarray", "cftime")},
        jobs={j.job_id: j.status for j in list_jobs() if Path(j.output_dir).resolve() == root},
    )
