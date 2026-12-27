from __future__ import annotations

import asyncio
import csv
import gzip
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
import zlib
from collections import OrderedDict
from pathlib import Path

import httpx

from cmipget import models as m
from cmipget.core.filesystem import default_cache_dir, file_lock
from cmipget.discovery.nodes import _HttpClientOwner, stream_same_origin
from cmipget.discovery.semantics import _variant_sort_key

CLOUD_CATALOGS: dict[m.SingleCloudProvider, tuple[str, str]] = {
    "gcs": ("https://storage.googleapis.com/cmip6/pangeo-cmip6.csv.gz", "pangeo-cmip6-gcs.csv.gz"),
    "aws": ("https://cmip6-pds.s3.amazonaws.com/pangeo-cmip6.csv.gz", "pangeo-cmip6-aws.csv.gz"),
}
_MAX_GZ_BYTES, _SCHEMA_V = 128 * 1024 * 1024, 2
_BAD_ZSTORE_RE = re.compile(r"[\x00-\x1f\x7f\s\\?#]|::")
_COLS = ("activity_id", "institution_id", "source_id", "experiment_id", "member_id",
         "table_id", "variable_id", "grid_label", "version", "zstore")
_COLS_SQL = ",".join(_COLS)
_FILTERS = (("source_id", "source_id"), ("experiment_id", "experiment_id"),
            ("variable_id", "variable_id"), ("table_id", "table_id"),
            ("member_id", "variant_label"), ("grid_label", "grid_label"),
            ("activity_id", "activity_id"), ("institution_id", "institution_id"))
_SQL_SCHEMA = (
    "CREATE TABLE meta (size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, schema_v INTEGER);"
    "CREATE TABLE stores (activity_id TEXT, institution_id TEXT, source_id TEXT NOT NULL,"
    " experiment_id TEXT NOT NULL, member_id TEXT NOT NULL, table_id TEXT NOT NULL,"
    " variable_id TEXT NOT NULL, grid_label TEXT NOT NULL, version TEXT, zstore TEXT NOT NULL,"
    " is_latest INTEGER NOT NULL);"
)
_DB_LOCK = threading.Lock()
_DB_CACHE: OrderedDict[tuple[str, int, int, int, int, int], sqlite3.Connection] = OrderedDict()

def validate_zstore(zstore: str, provider: m.SingleCloudProvider) -> str:
    """Ensure zstore uses the expected cloud scheme without :: chaining or traversal."""
    s, exp = zstore.strip(), ("gs://" if provider == "gcs" else "s3://")
    if not s.startswith(exp) or len(s) <= len(exp) or _BAD_ZSTORE_RE.search(s):
        raise ValueError(f"Unsafe or invalid {provider} Zarr URI: {zstore!r}")
    rest = s[len(exp):].strip("/")
    if not rest or ".." in rest.split("/"):
        raise ValueError(f"Unsafe or empty {provider} Zarr path: {zstore!r}")
    return s

def zstore_to_https(zstore: str) -> str:
    s = zstore.strip()
    if s.startswith("gs://cmip6/"):
        return "https://storage.googleapis.com/cmip6/" + s[11:].lstrip("/")
    if s.startswith("s3://cmip6-pds/"):
        return "https://cmip6-pds.s3.amazonaws.com/" + s[15:].lstrip("/")
    return s

def _evict_db(db: Path) -> None:
    k0 = str(db)
    with _DB_LOCK:
        for k in [k for k in _DB_CACHE if k[0] == k0]:
            _DB_CACHE.pop(k).close()

def _commit_catalog(lock_path: Path, tmp_path: Path, target: Path) -> None:
    with gzip.open(tmp_path, mode="rb") as gz:
        gz.read(1)
    with file_lock(lock_path):
        os.replace(tmp_path, target)

def _unlink_locked(lock_path: Path, *paths: Path) -> None:
    for p in paths:
        if p.suffix == ".sqlite":
            _evict_db(p)
    with file_lock(lock_path):
        for p in paths:
            if p.exists() and not p.is_symlink():
                p.unlink(missing_ok=True)

def _iter_csv_tuples(csv_gz: Path, prov: m.SingleCloudProvider):
    with gzip.open(csv_gz, mode="rt", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        if not (hdr := next(reader, None)):
            return
        cmap = {name: i for i, name in enumerate(hdr)}
        idx = tuple(cmap.get(c, -1) for c in _COLS)
        if (z_i := idx[9]) < 0:
            return
        head = idx[:9]
        for row in reader:
            n = len(row)
            try:
                z = validate_zstore(row[z_i].strip() if z_i < n else "", prov)
            except ValueError:
                continue
            yield (*(row[i] if 0 <= i < n else "" for i in head), z)

def _ver_key(v: str) -> tuple[int, int, str]:
    raw = v.lstrip("v")
    return (1, int(raw), raw) if raw.isascii() and raw.isdigit() else (0, 0, raw)


def _build_index(csv_gz: Path, db: Path, prov: m.SingleCloudProvider, sz: int, mt: int) -> None:
    if db.is_symlink():
        raise OSError(f"Refusing symlinked cloud index path: {db}")
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=csv_gz.parent, prefix=f".{db.name}.", suffix=".tmp", delete=False
        ) as fh:
            tmp = Path(fh.name)
        conn = sqlite3.connect(tmp)
        try:
            conn.executescript("PRAGMA synchronous=OFF; PRAGMA journal_mode=MEMORY;" + _SQL_SCHEMA)
            best: dict[tuple[str, ...], tuple[int, tuple[int, int, str]]] = {}
            batch: list[tuple[str | int, ...]] = []
            rowid = 0
            for r in _iter_csv_tuples(csv_gz, prov):
                rowid += 1
                k, vk = r[:8], _ver_key(r[8])
                if (prev := best.get(k)) is None or vk > prev[1]:
                    best[k] = (rowid, vk)
                batch.append((*r, 0))
                if len(batch) >= 2000:
                    conn.executemany("INSERT INTO stores VALUES (?,?,?,?,?,?,?,?,?,?,?)", batch)
                    batch.clear()
            if batch:
                conn.executemany("INSERT INTO stores VALUES (?,?,?,?,?,?,?,?,?,?,?)", batch)
                batch.clear()
            wins = [idx for idx, _ in best.values()]
            for i in range(0, len(wins), 900):
                chunk = wins[i : i + 900]
                marks = ",".join("?" * len(chunk))
                conn.execute(f"UPDATE stores SET is_latest = 1 WHERE rowid IN ({marks})", chunk)
            conn.executescript(
                "CREATE INDEX idx_lat ON stores "
                "(is_latest, variable_id, experiment_id, source_id, table_id);"
                "CREATE INDEX idx_src ON stores (source_id, experiment_id, table_id);"
            )
            conn.execute("INSERT INTO meta VALUES (?, ?, ?)", (sz, mt, _SCHEMA_V))
            conn.commit()
        finally:
            conn.close()
        with file_lock(csv_gz.parent / f".{db.name}.lock"):
            os.replace(tmp, db)
            tmp = None
        _evict_db(db)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

def _dedup_rows(
    rows: list[tuple[str, ...]], query: m.Query, *, need_latest: bool = True
) -> list[tuple[str, ...]]:
    if need_latest and query.latest:
        best: dict[tuple[str, ...], tuple[str, ...]] = {}
        for r in rows:
            k = r[:8]
            if (p := best.get(k)) is None or (r[8] != p[8] and _ver_key(r[8]) > _ver_key(p[8])):
                best[k] = r
        rows = list(best.values())
    if query.one_member:
        vkey, best2 = _variant_sort_key, {}
        for r in rows:
            k = (r[2], r[3], r[5], r[6], r[7])
            p = best2.get(k)
            if p is None:
                best2[k] = r
            else:
                rk, pk = vkey(r[4]), vkey(p[4])
                if rk < pk or (rk == pk and _ver_key(r[8]) > _ver_key(p[8])):
                    best2[k] = r
        rows = list(best2.values())
    return rows

def _query_conn(conn: sqlite3.Connection, query: m.Query) -> list[tuple[str, ...]]:
    clauses, params = (["is_latest = 1"] if query.latest else []), []
    for col, attr in _FILTERS:
        if wanted := getattr(query, attr):
            clauses.append(f"{col} IN ({','.join('?' * len(wanted))})")
            params.extend(wanted)
    if len(params) > 900:
        raise sqlite3.OperationalError("Too many SQL parameters")
    sql = f"SELECT {_COLS_SQL} FROM stores" + (" WHERE " + " AND ".join(clauses) if clauses else "")
    return _dedup_rows(conn.execute(sql, params).fetchall(), query, need_latest=False)

def _query_cached_db(
    db: Path, st: os.stat_result, query: m.Query
) -> list[tuple[str, ...]] | None:
    try:
        dst = os.lstat(db)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(dst.st_mode):
        raise OSError(f"Refusing symlinked cloud index path: {db}")
    key = (str(db), st.st_size, st.st_mtime_ns, dst.st_ino, dst.st_size, dst.st_mtime_ns)
    with _DB_LOCK:
        if (conn := _DB_CACHE.get(key)) is not None:
            _DB_CACHE.move_to_end(key)
            return _query_conn(conn, query)
    cand = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    try:
        if cand.execute("SELECT size, mtime_ns, schema_v FROM meta LIMIT 1").fetchone() != (
            st.st_size, st.st_mtime_ns, _SCHEMA_V
        ):
            cand.close()
            return None
        cand.execute("PRAGMA cache_size=-16000")
    except sqlite3.Error:
        cand.close()
        return None
    with _DB_LOCK:
        for k in [k for k in _DB_CACHE if k[0] == key[0]]:
            _DB_CACHE.pop(k).close()
        while len(_DB_CACHE) >= 4:
            _DB_CACHE.popitem(last=False)[1].close()
        _DB_CACHE[key] = cand
        return _query_conn(cand, query)

def _filter_catalog_file(
    csv_gz: Path, prov: m.SingleCloudProvider, query: m.Query
) -> list[tuple[str, ...]]:
    db = csv_gz.with_name(f"pangeo-cmip6-{prov}.sqlite")
    try:
        st = csv_gz.stat()
        if (rows := _query_cached_db(db, st, query)) is None:
            _build_index(csv_gz, db, prov, st.st_size, st.st_mtime_ns)
            rows = _query_cached_db(db, st, query)
        if rows is not None:
            return rows
    except (gzip.BadGzipFile, EOFError, zlib.error):
        raise
    except (sqlite3.Error, OSError):
        _evict_db(db)
    pos = {c: i for i, c in enumerate(_COLS)}
    active = tuple((pos[c], set(w)) for c, a in _FILTERS if (w := getattr(query, a)))
    rows = [t for t in _iter_csv_tuples(csv_gz, prov)
            if not active or all(t[i] in w for i, w in active)]
    return _dedup_rows(rows, query)

class CloudCatalogClient(_HttpClientOwner):
    """Client for Pangeo GCS & AWS CMIP6 Zarr catalogs with local .csv.gz + SQLite caching."""

    def __init__(
        self, *, proxy: str | None = None, timeout: float = 60.0,
        cache_dir: str | Path | None = None, ttl_seconds: int = 86400,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(proxy, timeout, http_client)
        self.ttl_seconds = ttl_seconds
        self._explicit_cache_dir = Path(cache_dir).expanduser() if cache_dir is not None else None
        self._locks: dict[str, asyncio.Lock] = {}

    def _cache_dir(self) -> Path:
        return self._explicit_cache_dir or (default_cache_dir() / "cloud")

    async def _ensure_catalog_unlocked(
        self, provider: m.SingleCloudProvider, *, refresh: bool = False
    ) -> Path:
        url, fn = CLOUD_CATALOGS[provider]
        cdir = self._cache_dir().resolve()
        target = cdir / fn
        try:
            st = os.lstat(target)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Refusing symlinked cloud catalog cache path: {target}")
            if (stat.S_ISREG(st.st_mode) and not refresh
                    and 0 <= time.time() - st.st_mtime < self.ttl_seconds):
                return target
        except FileNotFoundError:
            cdir.mkdir(parents=True, exist_ok=True)
        tmp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=cdir, prefix=f".{fn}.", suffix=".tmp", delete=False
            ) as fh:
                tmp = Path(fh.name)
            with tmp.open("wb") as out_fh:
                async with stream_same_origin(
                    self._get_client(), "GET", url, headers={"Accept-Encoding": "identity"}
                ) as resp:
                    resp.raise_for_status()
                    cenc = resp.headers.get("content-encoding", "").strip().lower()
                    ok_enc = (("", "identity") if resp.is_stream_consumed
                              else ("", "identity", "gzip", "x-gzip"))
                    if cenc not in ok_enc:
                        raise ValueError(f"Unexpected Content-Encoding {cenc!r} for {url}")
                    fn_it = resp.aiter_bytes if resp.is_stream_consumed else resp.aiter_raw
                    total = 0
                    async for chunk in fn_it(chunk_size=1 << 20):
                        total += len(chunk)
                        if total > _MAX_GZ_BYTES:
                            raise ValueError(f"Cloud catalog exceeded {_MAX_GZ_BYTES} bytes.")
                        await asyncio.to_thread(out_fh.write, chunk)
            await asyncio.to_thread(_commit_catalog, cdir / f".{fn}.lock", tmp, target)
            tmp = None
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        return target

    async def _ensure_catalog(
        self, provider: m.SingleCloudProvider, *, refresh: bool = False
    ) -> Path:
        async with self._locks.setdefault(provider, asyncio.Lock()):
            return await self._ensure_catalog_unlocked(provider, refresh=refresh)

    async def _load_provider_rows(
        self, provider: m.SingleCloudProvider, query: m.Query, *, refresh: bool
    ) -> list[tuple[str, ...]]:
        async with self._locks.setdefault(provider, asyncio.Lock()):
            cat = await self._ensure_catalog_unlocked(provider, refresh=refresh)
            db = cat.with_name(f"pangeo-cmip6-{provider}.sqlite")
            if not refresh:
                try:
                    rows = await asyncio.to_thread(_query_cached_db, db, os.stat(cat), query)
                    if rows is not None:
                        return rows
                except (sqlite3.Error, OSError):
                    _evict_db(db)
            try:
                return await asyncio.to_thread(_filter_catalog_file, cat, provider, query)
            except (gzip.BadGzipFile, EOFError, zlib.error, OSError):
                if refresh:
                    raise
                await asyncio.to_thread(_unlink_locked, cat.parent / f".{cat.name}.lock", cat, db)
                cat = await self._ensure_catalog_unlocked(provider, refresh=True)
                return await asyncio.to_thread(_filter_catalog_file, cat, provider, query)

    async def search(
        self, query: m.Query, *, provider: m.CloudProvider = "all", refresh: bool = False
    ) -> m.CloudSearchResult:
        provs: list[m.SingleCloudProvider] = ["gcs", "aws"] if provider == "all" else [provider]
        notices = ["Cloud Zarr stores (Pangeo GCS / AWS) are third-party CMIP6 mirrors without "
                   "original ESGF NetCDF SHA-256 digests."]
        if query.project == "cmip7":
            notices.append("Pangeo GCS/AWS physical Zarr catalogs cover CMIP6 only; use ESGF-NG "
                           "STAC (cmipget search -p cmip7) for CMIP7 data.")
            return m.CloudSearchResult(query=query, providers=provs, total_matched=0, returned=0,
                                       stores=[], notices=notices)
        for cond, msg in (
            ((query.frequency or query.realm) and not query.table_id,
             "Pangeo cloud catalogs index CMIP6 by table_id (e.g. Amon, Omon); pass -t / --table."),
            (bool(query.years), "Pangeo cloud search catalogs do not filter by --years; pass "
             "--years to `cmipget cloud download` to slice time coordinates during export."),
            (query.require_complete,
             "Cloud Zarr catalog search does not enforce --complete grouping."),
        ):
            if cond:
                notices.append(msg)
        paired, errors = [], []
        if len(provs) == 1:
            try:
                outcomes: list[object] = [
                    await self._load_provider_rows(provs[0], query, refresh=refresh)
                ]
            except Exception as exc:
                outcomes = [exc]
        else:
            outcomes = list(await asyncio.gather(
                *(self._load_provider_rows(p, query, refresh=refresh) for p in provs),
                return_exceptions=True,
            ))
        buckets: list[list[tuple[m.SingleCloudProvider, tuple[str, ...]]]] = []
        for prov, res in zip(provs, outcomes, strict=True):
            if isinstance(res, BaseException):
                if not isinstance(res, Exception):
                    raise res
                msg = f"Failed to query {prov} cloud catalog: {res}"
                errors.append(msg)
                notices.append(msg)
            else:
                buckets.append([(prov, r) for r in res])  # type: ignore[union-attr]
        if errors and len(errors) == len(provs):
            raise RuntimeError("; ".join(errors))
        total_paired = sum(len(b) for b in buckets)
        idx = 0
        while len(paired) < query.limit:
            added_any = False
            for b in buckets:
                if idx < len(b):
                    paired.append(b[idx])
                    added_any = True
                    if len(paired) >= query.limit:
                        break
            if not added_any:
                break
            idx += 1
        limited = [
            m.CloudStoreRecord.model_construct(
                provider=p, activity_id=r[0] or None, institution_id=r[1] or None, source_id=r[2],
                experiment_id=r[3], member_id=r[4], table_id=r[5], variable_id=r[6],
                grid_label=r[7], version=r[8] or None, zstore=r[9], https_url=zstore_to_https(r[9]),
            ) for p, r in paired
        ]
        return m.CloudSearchResult.model_construct(
            query=query, providers=provs, total_matched=total_paired,
            returned=len(limited), stores=limited, notices=notices,
        )
