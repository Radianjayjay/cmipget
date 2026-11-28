from __future__ import annotations

import asyncio
import csv
import gzip
import os
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from cmipget.models import (
    USER_AGENT,
    CloudProvider,
    CloudSearchResult,
    CloudStoreRecord,
    Layout,
    Query,
    SingleCloudProvider,
    parse_year_range,
)
from cmipget.planner import compute_sha256, resolve_cloud_dest_path, write_cloud_manifest_entry
from cmipget.semantics import _variant_sort_key
from cmipget.sources import (
    default_cache_dir,
    file_lock,
    has_control_chars,
    is_safe_http_url,
    same_origin,
)


class CloudUnavailableError(RuntimeError):
    """Raised when cloud Zarr dependencies (cmipget[cloud]) are missing."""


CLOUD_CATALOGS: dict[SingleCloudProvider, tuple[str, str]] = {
    "gcs": (
        "https://storage.googleapis.com/cmip6/pangeo-cmip6.csv.gz",
        "pangeo-cmip6-gcs.csv.gz",
    ),
    "aws": (
        "https://cmip6-pds.s3.amazonaws.com/pangeo-cmip6.csv.gz",
        "pangeo-cmip6-aws.csv.gz",
    ),
}

_NETCDF_SAFE_ENCODING_KEYS = frozenset(
    {"dtype", "_FillValue", "scale_factor", "add_offset", "units", "calendar"}
)
_MAX_CATALOG_GZ_BYTES = 128 * 1024 * 1024


def validate_zstore(zstore: str, provider: SingleCloudProvider) -> str:
    """Ensure zstore uses the expected cloud scheme without :: chaining or traversal."""
    s = zstore.strip()
    expected = "gs://" if provider == "gcs" else "s3://"
    if (
        not s.startswith(expected)
        or len(s) <= len(expected)
        or "::" in s
        or "\\" in s
        or "?" in s
        or "#" in s
        or has_control_chars(s)
        or any(c.isspace() for c in s)
    ):
        raise ValueError(f"Unsafe or invalid {provider} Zarr URI: {zstore!r}")
    rest = s[len(expected) :].strip("/")
    if not rest or any(seg == ".." for seg in rest.split("/")):
        raise ValueError(f"Unsafe or empty {provider} Zarr path: {zstore!r}")
    return s


def zstore_to_https(zstore: str) -> str:
    """Convert gs://cmip6/... or s3://cmip6-pds/... URI into its public HTTPS URL."""
    s = zstore.strip()
    if s.startswith("gs://cmip6/"):
        return "https://storage.googleapis.com/cmip6/" + s[len("gs://cmip6/") :].lstrip("/")
    if s.startswith("s3://cmip6-pds/"):
        return "https://cmip6-pds.s3.amazonaws.com/" + s[len("s3://cmip6-pds/") :].lstrip("/")
    return s


def _validate_gzip_file(path: Path) -> None:
    with gzip.open(path, mode="rb") as gz:
        gz.read(1)


def _commit_catalog_file(lock_path: Path, tmp_path: Path, target: Path) -> None:
    _validate_gzip_file(tmp_path)
    with file_lock(lock_path):
        os.replace(tmp_path, target)


def _unlink_catalog_locked(lock_path: Path, target: Path) -> None:
    with file_lock(lock_path):
        if target.exists() and not target.is_symlink():
            target.unlink(missing_ok=True)


def _filter_catalog_file(
    csv_gz_path: Path,
    provider: SingleCloudProvider,
    query: Query,
) -> list[CloudStoreRecord]:
    active_filters = tuple(
        (col, set(wanted))
        for col, wanted in (
            ("source_id", query.source_id),
            ("experiment_id", query.experiment_id),
            ("variable_id", query.variable_id),
            ("table_id", query.table_id),
            ("member_id", query.variant_label),
            ("grid_label", query.grid_label),
            ("activity_id", query.activity_id),
            ("institution_id", query.institution_id),
        )
        if wanted
    )
    matched: list[CloudStoreRecord] = []
    with gzip.open(csv_gz_path, mode="rt", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if active_filters and not all(
                row.get(col, "") in wanted for col, wanted in active_filters
            ):
                continue
            raw_z = (row.get("zstore") or "").strip()
            try:
                zstore = validate_zstore(raw_z, provider)
            except ValueError:
                continue
            matched.append(
                CloudStoreRecord(
                    provider=provider,
                    activity_id=row.get("activity_id") or None,
                    institution_id=row.get("institution_id") or None,
                    source_id=row.get("source_id") or "",
                    experiment_id=row.get("experiment_id") or "",
                    member_id=row.get("member_id") or "",
                    table_id=row.get("table_id") or "",
                    variable_id=row.get("variable_id") or "",
                    grid_label=row.get("grid_label") or "",
                    version=row.get("version") or None,
                    zstore=zstore,
                    https_url=zstore_to_https(zstore),
                )
            )
    return matched


class CloudCatalogClient:
    """Client for Pangeo GCS & AWS CMIP6 Zarr catalogs with local .csv.gz caching."""

    def __init__(
        self,
        *,
        proxy: str | None = None,
        timeout: float = 60.0,
        cache_dir: str | Path | None = None,
        ttl_seconds: int = 86400,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.proxy = proxy
        self.timeout = timeout
        self._explicit_cache_dir = Path(cache_dir).expanduser() if cache_dir is not None else None
        self.ttl_seconds = ttl_seconds
        self._owns_client = http_client is None
        self._client = http_client
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                proxy=self.proxy,
                timeout=httpx.Timeout(self.timeout),
                follow_redirects=False,
                headers={"User-Agent": USER_AGENT},
            )
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> CloudCatalogClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _cache_dir(self) -> Path:
        return self._explicit_cache_dir or (default_cache_dir() / "cloud")

    async def _ensure_catalog_unlocked(
        self,
        provider: SingleCloudProvider,
        *,
        refresh: bool = False,
    ) -> Path:
        url, filename = CLOUD_CATALOGS[provider]
        cdir = self._cache_dir().resolve()
        cdir.mkdir(parents=True, exist_ok=True)
        target = cdir / filename
        if target.is_symlink():
            raise ValueError(f"Refusing symlinked cloud catalog cache path: {target}")
        if target.is_file() and not refresh:
            age = time.time() - target.stat().st_mtime
            if 0 <= age < self.ttl_seconds:
                return target

        tmp_path: Path | None = None
        client = self._get_client()
        lock_path = cdir / f".{filename}.lock"
        try:
            with tempfile.NamedTemporaryFile(
                dir=cdir,
                prefix=f".{filename}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)

            cur = url
            for _ in range(4):
                total_bytes = 0
                chunks_fh = tmp_path.open("wb")
                write_task: asyncio.Task[int] | None = None
                redirected = False
                try:
                    async with client.stream(
                        "GET", cur, headers={"Accept-Encoding": "identity"}, follow_redirects=False
                    ) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("location")
                            if not loc:
                                raise RuntimeError(f"Redirect without Location from {cur}")
                            nxt = urljoin(cur, loc)
                            if not is_safe_http_url(nxt) or not same_origin(nxt, url):
                                raise RuntimeError(
                                    f"Refusing cross-origin or unsafe redirect: {nxt}"
                                )
                            cur = nxt
                            redirected = True
                        else:
                            resp.raise_for_status()
                            cenc = resp.headers.get("content-encoding", "").strip().lower()
                            if resp.is_stream_consumed:
                                if cenc and cenc != "identity":
                                    raise ValueError(
                                        f"Unexpected Content-Encoding {cenc!r} for {cur}"
                                    )
                                byte_iter = resp.aiter_bytes(chunk_size=1024 * 1024)
                            else:
                                if cenc and cenc not in ("identity", "gzip", "x-gzip"):
                                    raise ValueError(
                                        f"Unexpected Content-Encoding {cenc!r} for {cur}"
                                    )
                                byte_iter = resp.aiter_raw(chunk_size=1024 * 1024)
                            async for chunk in byte_iter:
                                total_bytes += len(chunk)
                                if total_bytes > _MAX_CATALOG_GZ_BYTES:
                                    raise ValueError(
                                        f"Cloud catalog exceeded {_MAX_CATALOG_GZ_BYTES} bytes."
                                    )
                                write_task = asyncio.create_task(
                                    asyncio.to_thread(chunks_fh.write, chunk)
                                )
                                await write_task
                                write_task = None
                finally:
                    if write_task is not None:
                        await asyncio.gather(write_task, return_exceptions=True)
                    chunks_fh.close()
                if not redirected:
                    break
            else:
                raise RuntimeError(f"Too many redirects from {url}")

            await asyncio.to_thread(_commit_catalog_file, lock_path, tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        return target

    async def _ensure_catalog(
        self,
        provider: SingleCloudProvider,
        *,
        refresh: bool = False,
    ) -> Path:
        lock = self._locks.setdefault(provider, asyncio.Lock())
        async with lock:
            return await self._ensure_catalog_unlocked(provider, refresh=refresh)

    async def _load_provider_rows(
        self,
        provider: SingleCloudProvider,
        query: Query,
        *,
        refresh: bool,
    ) -> list[CloudStoreRecord]:
        lock = self._locks.setdefault(provider, asyncio.Lock())
        async with lock:
            cat_path = await self._ensure_catalog_unlocked(provider, refresh=refresh)
            try:
                return await asyncio.to_thread(_filter_catalog_file, cat_path, provider, query)
            except (gzip.BadGzipFile, EOFError, zlib.error, OSError):
                if refresh:
                    raise
                lock_path = cat_path.parent / f".{cat_path.name}.lock"
                await asyncio.to_thread(_unlink_catalog_locked, lock_path, cat_path)
                cat_path = await self._ensure_catalog_unlocked(provider, refresh=True)
                return await asyncio.to_thread(_filter_catalog_file, cat_path, provider, query)

    async def search(
        self,
        query: Query,
        *,
        provider: CloudProvider = "all",
        refresh: bool = False,
    ) -> CloudSearchResult:
        providers: list[SingleCloudProvider] = (
            ["gcs", "aws"] if provider == "all" else [provider]
        )
        notices = [
            "Cloud Zarr stores (Pangeo GCS / AWS) are third-party CMIP6 mirrors without "
            "original ESGF NetCDF SHA-256 digests."
        ]
        if query.project == "cmip7":
            notices.append(
                "Pangeo GCS/AWS physical Zarr catalogs cover CMIP6 only; use ESGF-NG STAC "
                "(cmipget search -p cmip7) for CMIP7 data."
            )
            return CloudSearchResult(
                query=query,
                providers=providers,
                total_matched=0,
                returned=0,
                stores=[],
                notices=notices,
            )
        if (query.frequency or query.realm) and not query.table_id:
            notices.append(
                "Pangeo cloud catalogs index CMIP6 by table_id "
                "(e.g. Amon, Omon); pass -t / --table."
            )
        if query.years:
            notices.append(
                "Pangeo cloud search catalogs do not filter by --years; pass --years to "
                "`cmipget cloud download` to slice time coordinates during export."
            )
        if query.require_complete:
            notices.append("Cloud Zarr catalog search does not enforce --complete grouping.")

        all_stores: list[CloudStoreRecord] = []
        errors: list[str] = []
        for prov in providers:
            try:
                rows = await self._load_provider_rows(prov, query, refresh=refresh)
                all_stores.extend(rows)
            except Exception as exc:
                msg = f"Failed to query {prov} cloud catalog: {exc}"
                errors.append(msg)
                notices.append(msg)

        if errors and len(errors) == len(providers):
            raise RuntimeError("; ".join(errors))

        if query.latest:
            latest_map: dict[tuple[object, ...], CloudStoreRecord] = {}
            for st in all_stores:
                key = (
                    st.provider,
                    st.activity_id,
                    st.institution_id,
                    st.source_id,
                    st.experiment_id,
                    st.member_id,
                    st.table_id,
                    st.variable_id,
                    st.grid_label,
                )
                prev = latest_map.get(key)
                ver = (st.version or "").lstrip("v")
                pver = (prev.version or "").lstrip("v") if prev else ""
                if prev is None or ver > pver:
                    latest_map[key] = st
            all_stores = list(latest_map.values())

        if query.one_member:
            member_map: dict[tuple[object, ...], CloudStoreRecord] = {}
            for st in all_stores:
                key = (
                    st.provider,
                    st.source_id,
                    st.experiment_id,
                    st.table_id,
                    st.variable_id,
                    st.grid_label,
                )
                prev = member_map.get(key)
                if prev is None or (
                    _variant_sort_key(st.member_id) < _variant_sort_key(prev.member_id)
                ):
                    member_map[key] = st
            all_stores = list(member_map.values())

        total_matched = len(all_stores)
        limited = all_stores[: query.limit]
        return CloudSearchResult(
            query=query,
            providers=providers,
            total_matched=total_matched,
            returned=len(limited),
            stores=limited,
            notices=notices,
        )


def materialize_cloud_store(
    store: CloudStoreRecord,
    output_dir: str | Path,
    *,
    layout: Layout = "compact",
    years: str | None = None,
    proxy: str | None = None,
) -> dict[str, Any]:
    """Open a Pangeo cloud Zarr store anonymously and export as local NetCDF4 + manifest."""
    validate_zstore(store.zstore, store.provider)
    try:
        import cftime  # noqa: F401  # type: ignore[import-not-found]
        import fsspec  # noqa: F401  # type: ignore[import-not-found]
        import h5netcdf  # noqa: F401  # type: ignore[import-not-found]
        import xarray as xr  # type: ignore[import-not-found]
        import zarr  # noqa: F401  # type: ignore[import-not-found]

        if store.provider == "gcs":
            import gcsfs  # noqa: F401  # type: ignore[import-not-found]
        else:
            import s3fs  # noqa: F401  # type: ignore[import-not-found]
    except ImportError as exc:
        raise CloudUnavailableError(
            "Cloud NetCDF export requires optional dependencies: pip install 'cmipget[cloud]'"
        ) from exc

    year_range = parse_year_range(years)
    out_root, dest = resolve_cloud_dest_path(Path(output_dir), layout, store, years=years)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        raise ValueError(f"Refusing to write cloud export over symlink: {dest}")

    storage_opts: dict[str, Any]
    if store.provider == "gcs":
        storage_opts = {
            "token": "anon",
            "session_kwargs": {"proxy": proxy} if proxy else {"trust_env": True},
        }
    else:
        storage_opts = {"anon": True}
        if proxy:
            storage_opts["config_kwargs"] = {"proxies": {"http": proxy, "https": proxy}}

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".part",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
        orig_ds = xr.open_zarr(store.zstore, consolidated=True, storage_options=storage_opts)
        try:
            out_ds = orig_ds
            if year_range is not None:
                if "time" not in orig_ds.coords:
                    raise ValueError(f"Cannot slice years={years!r}: no 'time' coordinate.")
                years_coord = orig_ds["time"].dt.year
                mask = (years_coord >= year_range[0]) & (years_coord <= year_range[1])
                out_ds = orig_ds.sel(time=mask)
                if out_ds.sizes.get("time", 0) == 0:
                    raise ValueError(
                        f"No timesteps matched years={years!r} in {store.zstore}"
                    )
            for var in out_ds.variables.values():
                for key in list(var.encoding):
                    if key not in _NETCDF_SAFE_ENCODING_KEYS:
                        var.encoding.pop(key, None)
            out_ds.to_netcdf(tmp_path, engine="h5netcdf")
        finally:
            orig_ds.close()
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    size_bytes = dest.stat().st_size
    sha256 = compute_sha256(dest)
    source_tag = f"cloud_zarr_{store.provider}"
    note = "Materialized from cloud Zarr; SHA-256 is local export digest, not ESGF original."
    manifest_path = write_cloud_manifest_entry(
        out_root,
        store=store,
        dest=dest,
        size_bytes=size_bytes,
        sha256=sha256,
        source=source_tag,
        note=note,
    )
    return {
        "filename": dest.name,
        "dest_path": str(dest),
        "size_bytes": size_bytes,
        "sha256": sha256,
        "source": source_tag,
        "zstore": store.zstore,
        "manifest_path": str(manifest_path),
        "note": note,
    }
