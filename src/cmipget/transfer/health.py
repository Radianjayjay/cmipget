from __future__ import annotations

import json
import math
import threading
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

from cmipget.core.filesystem import default_cache_dir, file_lock
from cmipget.core.storage import _atomic_write_json

_PENALTY_TTL, _STATS_TTL = 86_400.0, 7 * 86_400.0
_KEYS = ("successes", "consecutive_failures", "consecutive_hard_failures")

def default_host_stats_path() -> Path:
    return default_cache_dir() / "host_stats.json"

@dataclass
class _HostStats:
    successes: int = 0
    consecutive_failures: int = 0
    consecutive_hard_failures: int = 0
    ewma_bps: float = 0.0
    updated_at: float = 0.0

def _parse_stats(raw: object, now: float) -> dict[str, _HostStats]:
    out: dict[str, _HostStats] = {}
    if not isinstance(raw, dict) or not isinstance(raw.get("hosts"), dict):
        return out
    for host, rec in raw["hosts"].items():
        if not isinstance(host, str) or not isinstance(rec, dict):
            continue
        with suppress(TypeError, ValueError, OverflowError):
            upd, ewma = float(rec.get("updated_at") or 0), float(rec.get("ewma_bps") or 0)
            s, cf, chf = (int(rec.get(k) or 0) for k in _KEYS)
            if (math.isfinite(upd) and math.isfinite(ewma) and upd > 0
                    and now - _STATS_TTL <= upd <= now + 300):
                if now - upd > _PENALTY_TTL:
                    cf = chf = 0
                out[host.lower().rstrip(".")] = _HostStats(
                    max(0, s), max(0, cf), max(0, chf), max(0.0, ewma), upd
                )
    return out

def _read_file(path: Path, now: float) -> dict[str, _HostStats]:
    if path.is_file() and not path.is_symlink():
        with suppress(OSError, ValueError):
            return _parse_stats(json.loads(path.read_text("utf-8")), now)
    return {}

class HostHealthTracker:
    def __init__(self, *, alpha: float = 0.4, persist_path: Path | None = None) -> None:
        if not (math.isfinite(alpha) and 0 < alpha <= 1):
            raise ValueError(f"alpha must be in (0, 1], got {alpha!r}")
        self._alpha, self.persist_path = alpha, persist_path
        self._lock = threading.Lock()
        self._stats: dict[str, _HostStats] = {}
    @staticmethod
    def _host(url: str) -> str:
        with suppress(ValueError):
            p = urlparse(url)
            port = p.port
            if host := (p.hostname or "").lower().rstrip("."):
                std = (p.scheme.lower(), port) in (("https", 443), ("http", 80))
                return f"{host}:{port}" if port is not None and not std else host
        return ""
    def _penalties(self, st: _HostStats, now: float) -> tuple[int, int]:
        expired = st.updated_at > 0 and now - st.updated_at > _PENALTY_TTL
        return (0, 0) if expired else (st.consecutive_failures, st.consecutive_hard_failures)
    def load(self) -> None:
        if self.persist_path:
            loaded = _read_file(self.persist_path, time.time())
            with self._lock:
                self._stats.update(loaded)
    def save(self) -> None:
        if (p := self.persist_path) is None or p.is_symlink():
            return
        with self._lock:
            snap = {h: _HostStats(**asdict(st)) for h, st in self._stats.items()}
        with suppress(OSError, ValueError), file_lock(p.parent / f".{p.name}.lock"):
            now = time.time()
            merged = _read_file(p, now)
            for h, st in snap.items():
                if st.updated_at > 0 and now - st.updated_at <= _STATS_TTL:
                    if (prev := merged.get(h)) is None or st.updated_at >= prev.updated_at:
                        merged[h] = st
            hosts = {h: asdict(s) for h, s in merged.items()}
            _atomic_write_json(p, json.dumps({"version": 1, "updated_at": now, "hosts": hosts}))
    def record_success(self, url: str, bytes_count: int, elapsed_s: float) -> None:
        if not (host := self._host(url)):
            return
        with self._lock:
            st = self._stats.setdefault(host, _HostStats())
            st.successes, st.consecutive_failures, st.consecutive_hard_failures = (
                st.successes + 1, 0, 0
            )
            st.updated_at = time.time()
            if bytes_count > 0 and elapsed_s > 0 and math.isfinite(bps := bytes_count / elapsed_s):
                a = self._alpha
                st.ewma_bps = bps if st.ewma_bps <= 0 else a * bps + (1 - a) * st.ewma_bps
    def record_failure(self, url: str, *, hard: bool = False) -> None:
        if not (host := self._host(url)):
            return
        with self._lock:
            st = self._stats.setdefault(host, _HostStats())
            st.consecutive_failures += 1
            st.consecutive_hard_failures += int(hard)
            st.updated_at = time.time()
    def status(self, url: str) -> str:
        with self._lock:
            if (st := self._stats.get(self._host(url))) is None:
                return "unknown"
            cf, chf = self._penalties(st, time.time())
            return "penalized" if (chf >= 1 or cf >= 2) else "seen"
    def is_penalized(self, url: str) -> bool:
        with self._lock:
            if (st := self._stats.get(self._host(url))) is None:
                return False
            cf, chf = self._penalties(st, time.time())
            return chf >= 1 or cf >= 2
    def evaluate(self, urls: list[str]) -> list[dict]:
        ranked = self.rank_urls(urls)
        now = time.time()
        with self._lock:
            out = []
            for u in ranked:
                h = self._host(u)
                st = self._stats.get(h)
                if st is None:
                    out.append(dict(
                        host=h, status="unknown", successes=0, recent_failures=0, ewma_bps=None
                    ))
                else:
                    cf, chf = self._penalties(st, now)
                    out.append(dict(
                        host=h, status="penalized" if (chf >= 1 or cf >= 2) else "seen",
                        successes=st.successes, recent_failures=cf, ewma_bps=round(st.ewma_bps),
                    ))
            return out
    def rank_urls(self, urls: list[str]) -> list[str]:
        now = time.time()
        with self._lock:
            snap = dict(self._stats)
        def _key(item: tuple[int, str]) -> tuple[int, float, int]:
            idx, u = item
            if (st := snap.get(self._host(u))) is None:
                return (1, 0.0, idx)
            cf, chf = self._penalties(st, now)
            if chf >= 1:
                return (3, float(chf), idx)
            if cf >= 2:
                return (2, float(cf), idx)
            return (0, -st.ewma_bps, idx) if st.successes > 0 else (1, 0.0, idx)
        return [u for _, u in sorted(enumerate(dict.fromkeys(urls)), key=_key)]
