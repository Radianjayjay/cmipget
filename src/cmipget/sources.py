from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, field_validator, model_validator

from cmipget.models import USER_AGENT, DatasetRecord, FileAsset, Query
from cmipget.semantics import parse_filename_years

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # Python 3.10 with tomli dependency
    try:
        import tomli as tomllib  # type: ignore[import-not-found,no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

DEFAULT_SOLR_ENDPOINTS: tuple[str, ...] = (
    "https://esgf.nci.org.au/esg-search/search",
    "https://esg-dn1.nsc.liu.se/esg-search/search",
    "https://esgf-data.dkrz.de/esg-search/search",
    "https://esgf-node.ipsl.upmc.fr/esg-search/search",
    "https://esgf-node.llnl.gov/esg-search/search",
)

_PENALTY_TTL_SECONDS = 86_400.0
_STATS_TTL_SECONDS = 7 * 86_400.0
_MAX_SOLR_BYTES = 4 * 1024 * 1024
_MAX_SOLR_SEARCH_BYTES = 16 * 1024 * 1024
_DUPLICATE_PROJECT_RE = re.compile(r"/(?:CMIP6/CMIP6|cmip6/cmip6|CMIP7/CMIP7|cmip7/cmip7)(?:/|$)")


def has_control_chars(s: str) -> bool:
    """Return True if s contains ASCII control characters or DEL."""
    return any(ord(c) < 32 or ord(c) == 127 for c in s)


def _is_private_or_local_host(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def is_safe_http_url(url: object, *, allow_private: bool = False) -> bool:
    """Return True if url is an http(s) string with valid host/port and SSRF guard."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    if has_control_chars(url) or any(c.isspace() for c in url) or "\\" in url:
        return False
    try:
        parsed = urlparse(url)
        _ = parsed.port
    except ValueError:
        return False
    if not parsed.hostname:
        return False
    if not allow_private:
        if parsed.username is not None or parsed.password is not None:
            return False
        if _is_private_or_local_host(parsed.hostname):
            return False
        # shortcut: host/IP check without DNS pre-resolution; add transport hook for DNS rebinding
    return True


def sanitize_download_urls(
    urls: list[str],
    *,
    filename: str | None = None,
    allow_private: bool = False,
) -> tuple[list[str], list[str]]:
    """Filter malformed URLs and prefer HTTPS ahead of public default-port HTTP."""
    primary: list[str] = []
    http_fallback: list[str] = []
    dropped: list[str] = []
    is_nc = bool(filename and filename.lower().endswith(".nc"))

    for raw in urls:
        if not is_safe_http_url(raw, allow_private=allow_private):
            dropped.append("unsafe_url")
            continue
        p = urlparse(raw)
        path = p.path or ""
        if not path or path == "/":
            dropped.append("empty_path")
        elif _DUPLICATE_PROJECT_RE.search(path):
            dropped.append("duplicate_project_path")
        elif is_nc and (
            path.endswith("/") or path.lower().endswith(("/catalog.xml", "/catalog.html"))
        ):
            dropped.append("directory_url")
        elif (
            p.scheme.lower() == "http"
            and p.port is None
            and p.hostname
            and not _is_private_or_local_host(p.hostname)
        ):
            https_u = "https://" + raw[7:]
            if https_u not in primary:
                primary.append(https_u)
            if raw not in http_fallback:
                http_fallback.append(raw)
        elif raw not in primary:
            primary.append(raw)

    return [*primary, *[u for u in http_fallback if u not in primary]], dropped


def same_origin(url_a: str, url_b: str) -> bool:
    """Return True if two URLs share scheme, host, and effective port without userinfo."""
    try:
        pa, pb = urlparse(url_a), urlparse(url_b)
        port_a, port_b = pa.port, pb.port
    except ValueError:
        return False
    if (
        pa.username is not None
        or pa.password is not None
        or pb.username is not None
        or pb.password is not None
        or not pa.hostname
        or not pb.hostname
    ):
        return False
    sa, sb = pa.scheme.lower(), pb.scheme.lower()
    if sa != sb or pa.hostname.lower().rstrip(".") != pb.hostname.lower().rstrip("."):
        return False
    eff_a = port_a if port_a is not None else (443 if sa == "https" else 80)
    eff_b = port_b if port_b is not None else (443 if sb == "https" else 80)
    return eff_a == eff_b


@contextmanager
def file_lock(lock_path: Path, *, blocking: bool = True) -> Iterator[None]:
    """Acquire an exclusive advisory lock on lock_path, failing closed on symlinks."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise ValueError(f"Refusing symlink lock file: {lock_path}")
    if fcntl is not None:
        with lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        # shortcut: non-POSIX fallback uses msvcrt 1-byte lock on lock_path
        with lock_path.open("a+b") as fh:
            fh.seek(0)
            if lock_path.stat().st_size == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        return
    if not blocking:
        raise OSError("Output locking unavailable on this platform")
    yield


def _safe_rel_local_path(local_path: str | None) -> str | None:
    if not local_path:
        return None
    if has_control_chars(local_path) or any(c.isspace() or c in "?#%" for c in local_path):
        return None
    posix = PurePosixPath(local_path.replace("\\", "/"))
    if posix.is_absolute():
        return None
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts or any(p == ".." or ":" in p for p in parts):
        return None
    return "/".join(parts)


def default_cache_dir() -> Path:
    """Return cmipget cache root evaluated dynamically from CMIPGET_CACHE_DIR."""
    env_dir = os.environ.get("CMIPGET_CACHE_DIR", "").strip()
    return Path(env_dir).expanduser() if env_dir else (Path.home() / ".cache" / "cmipget")


def default_host_stats_path() -> Path:
    """Return cross-session host_stats.json cache path evaluated dynamically."""
    return default_cache_dir() / "host_stats.json"


@dataclass
class _HostStats:
    successes: int = 0
    consecutive_failures: int = 0
    consecutive_hard_failures: int = 0
    ewma_bps: float = 0.0
    updated_at: float = 0.0


def _parse_host_stats_map(raw: object, now: float) -> dict[str, _HostStats]:
    out: dict[str, _HostStats] = {}
    if not isinstance(raw, dict) or not isinstance(raw.get("hosts"), dict):
        return out
    for host, rec in raw["hosts"].items():
        if not isinstance(host, str) or not isinstance(rec, dict):
            continue
        try:
            updated = float(rec.get("updated_at") or 0.0)
            ewma_bps = float(rec.get("ewma_bps") or 0.0)
            successes = int(rec.get("successes") or 0)
            cf = int(rec.get("consecutive_failures") or 0)
            chf = int(rec.get("consecutive_hard_failures") or 0)
        except (TypeError, ValueError):
            continue
        if (
            not math.isfinite(updated)
            or not math.isfinite(ewma_bps)
            or updated <= 0
            or (now - updated) > _STATS_TTL_SECONDS
            or updated > now + 300
        ):
            continue
        if (now - updated) > _PENALTY_TTL_SECONDS:
            cf, chf = 0, 0
        out[host.lower()] = _HostStats(
            successes=max(0, successes),
            consecutive_failures=max(0, cf),
            consecutive_hard_failures=max(0, chf),
            ewma_bps=max(0.0, ewma_bps),
            updated_at=updated,
        )
    return out


class HostHealthTracker:
    """Per-host download health & EWMA throughput tracker with optional disk persistence."""

    def __init__(
        self,
        *,
        alpha: float = 0.4,
        persist_path: Path | None = None,
    ) -> None:
        self._alpha = alpha
        self.persist_path = persist_path
        self._stats: dict[str, _HostStats] = {}

    @staticmethod
    def _host(url: str) -> str:
        try:
            p = urlparse(url)
            port = p.port
        except ValueError:
            return ""
        if not p.hostname:
            return ""
        host = p.hostname.lower()
        scheme = p.scheme.lower()
        if port is not None and not (
            (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
        ):
            return f"{host}:{port}"
        return host

    def _effective_penalties(self, st: _HostStats, now: float) -> tuple[int, int]:
        if st.updated_at > 0 and (now - st.updated_at) > _PENALTY_TTL_SECONDS:
            return 0, 0
        return st.consecutive_failures, st.consecutive_hard_failures

    def load(self) -> None:
        if self.persist_path is None:
            return
        p = self.persist_path
        if p.is_symlink() or not p.is_file():
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self._stats.update(_parse_host_stats_map(raw, time.time()))

    def save(self) -> None:
        if self.persist_path is None:
            return
        p = self.persist_path
        if p.is_symlink():
            return
        try:
            with file_lock(p.parent / f".{p.name}.lock"):
                now = time.time()
                merged: dict[str, _HostStats] = {}
                if p.is_file() and not p.is_symlink():
                    try:
                        disk_raw = json.loads(p.read_text(encoding="utf-8"))
                        merged.update(_parse_host_stats_map(disk_raw, now))
                    except (OSError, json.JSONDecodeError):
                        pass
                for host, st in self._stats.items():
                    if st.updated_at > 0 and (now - st.updated_at) <= _STATS_TTL_SECONDS:
                        prev = merged.get(host)
                        if prev is None or st.updated_at >= prev.updated_at:
                            merged[host] = st
                hosts_payload = {host: asdict(st) for host, st in merged.items()}
                payload = {"version": 1, "updated_at": now, "hosts": hosts_payload}
                tmp_path: Path | None = None
                try:
                    with tempfile.NamedTemporaryFile(
                        dir=p.parent,
                        prefix=f".{p.name}.",
                        suffix=".tmp",
                        delete=False,
                        mode="w",
                        encoding="utf-8",
                    ) as fh:
                        tmp_path = Path(fh.name)
                        fh.write(json.dumps(payload, indent=2))
                    os.replace(tmp_path, p)
                    tmp_path = None
                finally:
                    if tmp_path is not None:
                        tmp_path.unlink(missing_ok=True)
        except (OSError, ValueError):
            return

    def record_success(self, url: str, bytes_count: int, elapsed_s: float) -> None:
        host = self._host(url)
        if not host:
            return
        st = self._stats.setdefault(host, _HostStats())
        st.successes += 1
        st.consecutive_failures = 0
        st.consecutive_hard_failures = 0
        st.updated_at = time.time()
        if bytes_count > 0 and elapsed_s > 0:
            bps = bytes_count / elapsed_s
            st.ewma_bps = (
                bps if st.ewma_bps <= 0 else (self._alpha * bps + (1 - self._alpha) * st.ewma_bps)
            )

    def record_failure(self, url: str, *, hard: bool = False) -> None:
        host = self._host(url)
        if not host:
            return
        st = self._stats.setdefault(host, _HostStats())
        st.consecutive_failures += 1
        if hard:
            st.consecutive_hard_failures += 1
        st.updated_at = time.time()

    def status(self, url: str) -> str:
        if self._host(url) not in self._stats:
            return "unknown"
        return "penalized" if self.is_penalized(url) else "seen"

    def is_penalized(self, url: str) -> bool:
        host = self._host(url)
        st = self._stats.get(host)
        if st is None:
            return False
        cf, chf = self._effective_penalties(st, time.time())
        return chf >= 1 or cf >= 2

    def evaluate(self, urls: list[str]) -> list[dict]:
        routes = []
        for url in self.rank_urls(urls):
            host = self._host(url)
            st = self._stats.get(host)
            routes.append(
                dict(
                    host=host,
                    status=self.status(url),
                    successes=st.successes if st else 0,
                    recent_failures=self._effective_penalties(st, time.time())[0] if st else 0,
                    ewma_bps=round(st.ewma_bps) if st else None,
                )
            )
        return routes

    def rank_urls(self, urls: list[str]) -> list[str]:
        """Rank replica URLs: fast healthy -> unseen -> soft-penalized -> hard-penalized."""
        deduped: list[str] = []
        seen: set[str] = set()
        for u in urls:
            if u not in seen:
                seen.add(u)
                deduped.append(u)

        now = time.time()

        def _key(item: tuple[int, str]) -> tuple[int, float, int]:
            idx, u = item
            st = self._stats.get(self._host(u))
            if st is None:
                return (1, 0.0, idx)
            cf, chf = self._effective_penalties(st, now)
            if chf >= 1:
                return (3, float(chf), idx)
            if cf >= 2:
                return (2, float(cf), idx)
            if st.successes > 0:
                return (0, -st.ewma_bps, idx)
            return (1, 0.0, idx)

        ranked = sorted(enumerate(deduped), key=_key)
        return [u for _, u in ranked]


def _first_str(val: Any) -> str | None:
    if isinstance(val, list):
        return str(val[0]) if val else None
    return str(val) if val is not None else None


async def lookup_solr_replicas(
    filename: str,
    *,
    expected_sha256: str | None = None,
    expected_tracking_id: str | None = None,
    exclude_urls: set[str] | None = None,
    proxy: str | None = None,
    timeout: float = 8.0,
    endpoints: tuple[str, ...] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> list[str]:
    """Query legacy ESGF Solr endpoints for checksum/tracking_id-verified HTTPServer replicas."""
    if not filename or has_control_chars(filename):
        return []
    expected_sha = expected_sha256.strip().lower() if expected_sha256 else None
    if not expected_sha and not expected_tracking_id:
        return []
    target_endpoints = DEFAULT_SOLR_ENDPOINTS if endpoints is None else endpoints
    if not target_endpoints:
        return []
    seen = set(exclude_urls or set())
    params = {
        "project": "CMIP6",
        "type": "File",
        "title": filename,
        "latest": "true",
        "retracted": "false",
        "limit": "20",
        "format": "application/solr+json",
    }

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        proxy=proxy,
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )
    sem = asyncio.Semaphore(5)

    async def _query_ep(ep: str) -> list[str]:
        if not is_safe_http_url(ep):
            return []
        async with sem:
            try:
                async with client.stream(
                    "GET", ep, params=params, timeout=timeout, follow_redirects=False
                ) as resp:
                    if resp.status_code != 200:
                        return []
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        buf.extend(chunk)
                        if len(buf) > _MAX_SOLR_BYTES:
                            return []
                payload = json.loads(bytes(buf))
            except Exception:
                return []
        if not isinstance(payload, dict):
            return []
        resp_obj = payload.get("response")
        if not isinstance(resp_obj, dict):
            return []
        docs = resp_obj.get("docs")
        if not isinstance(docs, list):
            return []

        ep_found: list[str] = []
        local_seen = set(seen)
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            doc_title = _first_str(doc.get("title"))
            if not doc_title or doc_title != filename:
                continue

            doc_sha = _first_str(doc.get("checksum"))
            doc_ctype = (_first_str(doc.get("checksum_type")) or "").strip().lower()
            doc_tid = _first_str(doc.get("tracking_id"))
            is_sha256_field = bool(doc_sha) and doc_ctype in ("", "sha256", "sha-256")
            if expected_sha:
                if is_sha256_field:
                    assert doc_sha is not None
                    if doc_sha.strip().lower() != expected_sha:
                        continue
                elif not (expected_tracking_id and doc_tid and doc_tid == expected_tracking_id):
                    continue
            elif expected_tracking_id:
                if not doc_tid or doc_tid != expected_tracking_id:
                    continue

            for entry in doc.get("url") or []:
                if not isinstance(entry, str):
                    continue
                parts = entry.split("|")
                if len(parts) < 3 or parts[2].strip() != "HTTPServer":
                    continue
                candidate = parts[0].strip()
                if is_safe_http_url(candidate) and candidate not in local_seen:
                    local_seen.add(candidate)
                    ep_found.append(candidate)
        return ep_found

    try:
        pending = {asyncio.create_task(_query_ep(ep)) for ep in target_endpoints}
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    urls = task.result()
                    if urls:
                        return urls
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
    finally:
        if owns_client:
            await client.aclose()

    return []


def _solr_sha256(doc: dict[str, Any]) -> str | None:
    sha = (_first_str(doc.get("checksum")) or "").strip().lower()
    ctype = (_first_str(doc.get("checksum_type")) or "").strip().lower()
    if (
        len(sha) == 64
        and ctype in ("", "sha256", "sha-256")
        and all(c in "0123456789abcdef" for c in sha)
    ):
        return sha
    return None


async def search_solr_datasets(
    query: Query,
    *,
    health: dict[str, dict[str, int]] | None = None,
    proxy: str | None = None,
    timeout: float = 15.0,
    max_files: int = 2000,
    endpoints: tuple[str, ...] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[list[DatasetRecord], list[str]]:
    """Query CMIP6 ESGF Solr file index to supplement STAC coverage gaps."""
    target_endpoints = DEFAULT_SOLR_ENDPOINTS if endpoints is None else endpoints
    if not target_endpoints or max_files <= 0:
        return [], []

    params: list[tuple[str, str]] = [
        ("project", "CMIP6"),
        ("type", "File"),
        ("distrib", "true"),
        ("format", "application/solr+json"),
        ("latest", "true" if query.latest else "false"),
        ("retracted", "true" if query.retracted else "false"),
    ]
    for f in (
        "source_id",
        "experiment_id",
        "variable_id",
        "table_id",
        "frequency",
        "realm",
        "variant_label",
        "grid_label",
        "activity_id",
        "institution_id",
    ):
        params.extend((f, v) for v in getattr(query, f) if v)

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        proxy=proxy,
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )
    docs_collected: list[dict[str, Any]] = []
    any_ok = False
    last_err: Exception | None = None
    try:
        # shortcut: stops at first endpoint returning docs up to max_files
        for ep in target_endpoints:
            if not is_safe_http_url(ep):
                continue
            ep_docs: list[dict[str, Any]] = []
            offset, ep_ok = 0, True
            while len(ep_docs) < max_files:
                lim = min(500, max_files - len(ep_docs))
                try:
                    async with client.stream(
                        "GET",
                        ep,
                        params=[*params, ("offset", str(offset)), ("limit", str(lim))],
                        timeout=timeout,
                        follow_redirects=False,
                    ) as resp:
                        resp.raise_for_status()
                        buf = bytearray()
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            buf.extend(chunk)
                            if len(buf) > _MAX_SOLR_SEARCH_BYTES:
                                raise RuntimeError(
                                    f"Solr response exceeded {_MAX_SOLR_SEARCH_BYTES} bytes"
                                )
                    payload = json.loads(bytes(buf))
                    resp_obj = payload["response"]
                    raw_docs = resp_obj["docs"]
                    if not isinstance(raw_docs, list):
                        raise ValueError("Invalid Solr docs")
                except Exception as exc:
                    last_err, ep_ok = exc, False
                    break
                page = [d for d in raw_docs if isinstance(d, dict)]
                ep_docs.extend(page)
                any_ok = True
                nf = resp_obj.get("numFound")
                offset += len(page)
                if not page or len(page) < lim or (isinstance(nf, int) and offset >= nf):
                    break
            if health is not None:
                stats = health.setdefault("solr:" + str(httpx.URL(ep).host), {"ok": 0, "failed": 0})
                stats["ok" if ep_ok else "failed"] += 1
            if ep_ok and ep_docs:
                docs_collected = ep_docs
                break
    finally:
        if owns_client:
            await client.aclose()

    if not any_ok:
        return [], [f"CMIP6 Solr search failed on all endpoints ({last_err})."]

    datasets_by_id: dict[str, DatasetRecord] = {}
    files_by_ds: dict[str, dict[str, FileAsset]] = {}
    for doc in docs_collected:
        if any(
            (_first_str(doc.get(key)) or "").lower() == str(not requested).lower()
            for key, requested in (("latest", query.latest), ("retracted", query.retracted))
        ):
            continue
        fn = _first_str(doc.get("title"))
        bad_fn = (
            not fn
            or not fn.endswith(".nc")
            or has_control_chars(fn)
            or "/" in fn
            or "\\" in fn
            or ".." in fn
            or any(c.isspace() for c in fn)
        )
        if bad_fn or fn is None:
            continue
        raw_urls = [
            parts[0].strip()
            for e in (doc.get("url") or [])
            if isinstance(e, str)
            and len(parts := e.split("|")) >= 3
            and parts[2].strip().lower() == "httpserver"
        ]
        clean_urls, _ = sanitize_download_urls(raw_urls, filename=fn, allow_private=False)
        if not clean_urls:
            continue

        raw_ds = _first_str(doc.get("dataset_id"))
        ds_id = raw_ds.split("|", 1)[0].strip() if raw_ds else ""
        # Solr may report file version 1 for a dated CMIP6 dataset.
        suffix = ds_id.rsplit(".", 1)[-1]
        ver = suffix if re.fullmatch(r"v[0-9]+", suffix) else _first_str(doc.get("version"))
        if ver and ver.isdigit():
            ver = f"v{ver}"
        src = _first_str(doc.get("source_id"))
        exp = _first_str(doc.get("experiment_id"))
        var = _first_str(doc.get("variable_id"))
        tbl, freq = _first_str(doc.get("table_id")), _first_str(doc.get("frequency"))
        rlzn = _first_str(doc.get("variant_label")) or _first_str(doc.get("member_id"))
        grid, inst = _first_str(doc.get("grid_label")), _first_str(doc.get("institution_id"))
        raw_acts, raw_realms = doc.get("activity_id"), doc.get("realm")
        acts = (
            [str(x) for x in raw_acts if x]
            if isinstance(raw_acts, list)
            else ([str(raw_acts)] if raw_acts else [])
        )
        realms = (
            [str(x) for x in raw_realms if x]
            if isinstance(raw_realms, list)
            else ([str(raw_realms)] if raw_realms else [])
        )
        if not ds_id:
            parts = [
                p
                for p in (
                    "CMIP6",
                    acts[0] if acts else None,
                    inst,
                    src,
                    exp,
                    rlzn,
                    tbl,
                    var,
                    grid,
                    ver,
                )
                if p
            ]
            ds_id = ".".join(parts) if len(parts) > 1 else f"CMIP6.solr.{fn}"

        sha = _solr_sha256(doc)
        sz_val = doc.get("size")
        sz_raw = sz_val[0] if isinstance(sz_val, list) and sz_val else sz_val
        size_b = None
        if isinstance(sz_raw, int) and not isinstance(sz_raw, bool) and sz_raw >= 0:
            size_b = sz_raw
        elif isinstance(sz_raw, float) and sz_raw.is_integer() and sz_raw >= 0:
            size_b = int(sz_raw)
        tid = _first_str(doc.get("tracking_id"))
        lp = (
            _safe_rel_local_path(f"{ds_id.replace('.', '/')}/{fn}")
            if ds_id.startswith("CMIP6.")
            else None
        )
        yr = parse_filename_years(fn)

        if ds_id not in datasets_by_id:
            datasets_by_id[ds_id] = DatasetRecord(
                id=ds_id,
                project="cmip6",
                source_id=src,
                experiment_id=exp,
                variable_id=var,
                table_id=tbl,
                frequency=freq,
                realm=realms,
                variant_label=rlzn,
                grid_label=grid,
                activity_id=acts,
                institution_id=inst,
                version=ver,
                discovery_node="solr",
            )
            files_by_ds[ds_id] = {}
        fmap = files_by_ds[ds_id]
        if fn in fmap:
            ex = fmap[fn]
            if ex.sha256 and sha and ex.sha256.lower() != sha:
                continue
            merged, _ = sanitize_download_urls(
                [ex.href, *ex.alternate_urls, *clean_urls], filename=fn, allow_private=False
            )
            if merged:
                ex.href, ex.alternate_urls = merged[0], merged[1:]
            ex.sha256 = ex.sha256 or sha
            ex.size_bytes = ex.size_bytes if ex.size_bytes is not None else size_b
            ex.tracking_id = ex.tracking_id or tid
            ex.local_path = ex.local_path or lp
        else:
            fmap[fn] = FileAsset(
                filename=fn,
                href=clean_urls[0],
                alternate_urls=clean_urls[1:],
                size_bytes=size_b,
                sha256=sha,
                local_path=lp,
                tracking_id=tid,
                node=_first_str(doc.get("data_node")),
                start_year=yr[0] if yr else None,
                end_year=yr[1] if yr else None,
                source="solr",
            )

    out: list[DatasetRecord] = []
    for ds_id, ds in datasets_by_id.items():
        flist = list(files_by_ds[ds_id].values())
        if flist:
            szs = [f.size_bytes for f in flist if f.size_bytes is not None]
            ds.files = flist
            ds.total_size_bytes = sum(szs) if szs else None
            out.append(ds)
    return out, []


class MirrorRule(BaseModel):
    """Configurable mirror URL rewrite or base prefix rule."""

    base_url: str | None = None
    match_prefix: str | None = None
    replace_prefix: str | None = None
    priority: Literal["prefer", "fallback"] = "prefer"

    @field_validator("base_url", "match_prefix", "replace_prefix", mode="before")
    @classmethod
    def _strip_optional(cls, val: object) -> str | None:
        if val is None:
            return None
        s = str(val).strip()
        return s or None

    @model_validator(mode="after")
    def _validate_rule(self) -> MirrorRule:
        has_base = self.base_url is not None
        has_rewrite = self.match_prefix is not None or self.replace_prefix is not None
        if not has_base and not has_rewrite:
            raise ValueError(
                "MirrorRule requires either base_url or match_prefix + replace_prefix."
            )
        if has_base and not is_safe_http_url(self.base_url, allow_private=True):
            raise ValueError(f"Unsafe mirror base_url: {self.base_url!r}")
        if has_rewrite:
            if not self.match_prefix or not self.replace_prefix:
                raise ValueError(
                    "MirrorRule rewrite requires both match_prefix and replace_prefix."
                )
            if not is_safe_http_url(self.match_prefix, allow_private=True) or not is_safe_http_url(
                self.replace_prefix, allow_private=True
            ):
                raise ValueError(
                    "MirrorRule prefixes must be valid http(s) URLs without whitespace."
                )
        return self


def parse_mirror_spec(spec: str) -> MirrorRule:
    """Parse CLI/env mirror spec like 'https://mirror/' or 'https://src=>https://dst'."""
    raw = spec.strip()
    if not raw:
        raise ValueError("Empty mirror specification.")
    priority: Literal["prefer", "fallback"] = "prefer"
    if raw.startswith("fallback:"):
        priority = "fallback"
        raw = raw[len("fallback:") :].strip()
    elif raw.startswith("prefer:"):
        priority = "prefer"
        raw = raw[len("prefer:") :].strip()

    if "=>" in raw:
        left, right = raw.split("=>", 1)
        return MirrorRule(
            match_prefix=left.strip(),
            replace_prefix=right.strip(),
            priority=priority,
        )
    return MirrorRule(base_url=raw, priority=priority)


def _default_mirrors_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "cmipget" / "mirrors.toml"


def _parse_mirrors_toml(cfg: Path) -> list[MirrorRule]:
    if not cfg.is_file():
        return []
    if tomllib is None:
        raise RuntimeError(f"Cannot parse {cfg}: tomllib/tomli unavailable.")

    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    raw_rules = data.get("mirrors") or []
    if not isinstance(raw_rules, list):
        raise ValueError(f"Invalid 'mirrors' table in {cfg}")

    rules: list[MirrorRule] = []
    for item in raw_rules:
        if not isinstance(item, dict):
            raise ValueError(f"Invalid mirror entry in {cfg}: {item!r}")
        rules.append(
            MirrorRule(
                base_url=item.get("base_url") or item.get("base"),
                match_prefix=item.get("match_prefix"),
                replace_prefix=item.get("replace_prefix"),
                priority=item.get("priority", "prefer"),
            )
        )
    return rules


def load_mirror_rules(
    explicit: list[str] | None = None,
    config_path: Path | None = None,
) -> list[MirrorRule]:
    """Load mirror rules: explicit > explicit config_path > CMIPGET_MIRRORS > default toml."""
    if explicit is not None:
        out: list[MirrorRule] = []
        for s in explicit:
            if not isinstance(s, str) or not s.strip():
                raise ValueError("Empty mirror specification.")
            out.append(parse_mirror_spec(s))
        return out

    if config_path is not None:
        if not config_path.is_file():
            raise FileNotFoundError(f"Mirror config not found: {config_path}")
        return _parse_mirrors_toml(config_path)

    env_val = os.environ.get("CMIPGET_MIRRORS", "").strip()
    if env_val:
        parts = [p.strip() for chunk in env_val.splitlines() for p in chunk.split(",")]
        return [parse_mirror_spec(p) for p in parts if p]

    return _parse_mirrors_toml(_default_mirrors_path())


def _prefix_matches(url: str, prefix: str) -> bool:
    if not url.startswith(prefix):
        return False
    if prefix.endswith("/") or len(url) == len(prefix):
        return True
    return url[len(prefix)] == "/"


def expand_mirror_urls(
    urls: list[str],
    local_path: str | None,
    rules: list[MirrorRule],
) -> list[str]:
    """Expand candidate URLs with prefer/fallback mirrors while enforcing boundary safety."""
    if not rules:
        return list(urls)

    preferred: list[str] = []
    fallback: list[str] = []
    safe_rel = _safe_rel_local_path(local_path)

    for rule in rules:
        target = preferred if rule.priority == "prefer" else fallback
        if rule.match_prefix and rule.replace_prefix:
            for u in urls:
                if _prefix_matches(u, rule.match_prefix):
                    rest = u[len(rule.match_prefix) :].lstrip("/")
                    cand = (
                        f"{rule.replace_prefix.rstrip('/')}/{rest}" if rest else rule.replace_prefix
                    )
                    if is_safe_http_url(cand, allow_private=True):
                        target.append(cand)
        if rule.base_url and safe_rel:
            cand = f"{rule.base_url.rstrip('/')}/{safe_rel}"
            if is_safe_http_url(cand, allow_private=True):
                target.append(cand)

    merged: list[str] = []
    seen: set[str] = set()
    for u in [*preferred, *urls, *fallback]:
        if is_safe_http_url(u, allow_private=True) and u not in seen:
            seen.add(u)
            merged.append(u)
    return merged


def load_local_roots(explicit: list[str] | None = None) -> list[Path]:
    """Resolve local read-only CMIP directories from explicit list or CMIPGET_LOCAL_ROOTS."""
    roots: list[Path] = []
    seen: set[Path] = set()
    if explicit is not None:
        for s in explicit:
            if not isinstance(s, str) or not s.strip():
                raise ValueError("Empty local_root path.")
            p = Path(s.strip()).expanduser().resolve()
            if not p.is_dir():
                raise FileNotFoundError(f"Local root directory not found: {p}")
            if p not in seen:
                seen.add(p)
                roots.append(p)
        return roots

    env_val = os.environ.get("CMIPGET_LOCAL_ROOTS", "").strip()
    if env_val:
        raw_items: list[str] = []
        for chunk in env_val.split(os.pathsep):
            raw_items.extend(p.strip() for p in chunk.split(",") if p.strip())
        for raw in raw_items:
            p = Path(raw).expanduser().resolve()
            if p.is_dir() and p not in seen:
                seen.add(p)
                roots.append(p)
    return roots


def find_in_local_roots(
    roots: list[Path],
    *,
    filename: str,
    local_path: str | None,
    compact_relpath: Path,
) -> Path | None:
    """Locate an existing readable CMIP NetCDF file inside shared read-only directories."""
    if not roots or not filename or "/" in filename or "\\" in filename:
        return None
    if has_control_chars(filename):
        return None

    rel_candidates: list[Path] = []
    safe_drs = _safe_rel_local_path(local_path)
    if safe_drs:
        rel_candidates.append(Path(*safe_drs.split("/")))
    if not compact_relpath.is_absolute():
        rel_candidates.append(compact_relpath)
    rel_candidates.append(Path(filename))

    for root in roots:
        try:
            root_res = root.resolve()
        except (OSError, RuntimeError):
            continue
        for rel in rel_candidates:
            cand = root_res / rel
            try:
                resolved = cand.resolve(strict=True)
                if resolved.is_relative_to(root_res) and resolved.is_file():
                    return resolved
            except (OSError, RuntimeError):
                continue
    return None
