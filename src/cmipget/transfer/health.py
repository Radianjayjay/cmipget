from __future__ import annotations

import json
import math
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

from cmipget.core.filesystem import default_cache_dir, file_lock

_PENALTY_TTL_SECONDS = 86_400.0
_STATS_TTL_SECONDS = 7 * 86_400.0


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
