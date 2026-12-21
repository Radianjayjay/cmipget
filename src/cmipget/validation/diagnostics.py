"""Check local prerequisites and probe catalogues separately from transfer hosts."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

import httpx

from cmipget.core.space import _free_disk_bytes, _transfer_limits
from cmipget.discovery.solr import DEFAULT_SOLR_ENDPOINTS
from cmipget.discovery.stac import NODES
from cmipget.jobs.journal import writer_lock
from cmipget.jobs.manager import list_jobs
from cmipget.models import __version__
from cmipget.planning.approval import saved
from cmipget.transfer.health import HostHealthTracker


async def probe(client, url, kind, size=None):
    result = dict(kind=kind, host=HostHealthTracker._host(url), ok=False)
    try:
        headers = {"Range": "bytes=0-0", "Accept-Encoding": "identity"} if kind == "data" else {}
        async with client.stream("GET", url, headers=headers) as response:
            result["http"] = response.status_code
            if not response.is_success:
                return result
            if kind == "data":
                span = response.headers.get("content-range", "")
                result["range"] = response.status_code == 206 and span.startswith("bytes 0-0/")
                if response.status_code == 206 and not result["range"]:
                    result["error"] = "invalid_range"
                    return result
                if result["range"] and size is not None and span != f"bytes 0-0/{size}":
                    result["error"] = "size_mismatch"
                    return result
            else:
                buf = bytearray()
                async for chunk in response.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > 2_000_000:
                        raise ValueError("Oversized catalogue response")

                body = json.loads(buf)
                if (
                    not isinstance(body, dict)
                    or ("collections" if kind == "stac" else "response") not in body
                ):
                    raise ValueError("Unexpected response")
            result["ok"] = True
    except (httpx.HTTPError, ValueError, OSError) as exc:
        result["error"] = "TLS" if "certificate" in str(exc).lower() else type(exc).__name__
    return result


async def doctor(path: Path, key: str | None = None, offline: bool = False):
    plan = saved(key)[0] if key else None
    root = Path(plan.output_dir if plan else path).expanduser().resolve()
    parent = root
    while not parent.exists():
        parent = parent.parent
    try:
        with tempfile.TemporaryFile(dir=parent) as f:
            f.write(b"test")
            f.flush()
        writable = True
    except OSError:
        writable = False
    free = _free_disk_bytes(parent)
    disk_ok, _ = _transfer_limits(
        free,
        plan.bytes_to_download if plan else 0,
        None,
        bool(plan and any(f.status == "download" and f.size_bytes is None for f in plan.files)),
    )
    busy = False
    if root.is_dir():
        try:
            with writer_lock(root):
                pass
        except (OSError, ValueError):
            busy = True
    checks = []
    if not offline:
        endpoints = [(base + "/collections", "stac", None) for base, _ in NODES.values()]
        endpoints.extend(
            (
                url + "?type=Dataset&project=CMIP6&format=application%2Fsolr%2Bjson&limit=1",
                "solr",
                None,
            )
            for url in DEFAULT_SOLR_ENDPOINTS
        )
        if plan:
            seen = set()
            for item in plan.files:
                for url in item.urls:
                    host = HostHealthTracker._host(url)
                    if host not in seen:
                        endpoints.append((url, "data", item.size_bytes))
                        seen.add(host)
        sem = asyncio.Semaphore(6)
        async with httpx.AsyncClient(timeout=6, follow_redirects=False) as client:

            async def check(url, kind, size):
                async with sem:
                    try:
                        return await asyncio.wait_for(probe(client, url, kind, size), 10)
                    except asyncio.TimeoutError:
                        return dict(
                            kind=kind, host=HostHealthTracker._host(url), ok=False, error="timeout"
                        )

            checks = await asyncio.gather(*(check(*entry) for entry in endpoints))
    return dict(
        status="ok"
        if writable and disk_ok and not busy and all(c["ok"] for c in checks)
        else "review",
        version=__version__,
        python=sys.executable,
        module=__file__,
        output_dir=str(root),
        proxy_configured=any(
            v
            for k, v in os.environ.items()
            if k.lower() in ("http_proxy", "https_proxy", "all_proxy")
        ),
        writable=writable,
        disk_ok=disk_ok,
        free_bytes=free,
        writer_busy=busy,
        offline=offline,
        dependencies={
            name: bool(importlib.util.find_spec(name)) for name in ("netCDF4", "xarray", "cftime")
        },
        jobs={j.job_id: j.status for j in list_jobs() if Path(j.output_dir) == root},
        checks=checks,
    )
