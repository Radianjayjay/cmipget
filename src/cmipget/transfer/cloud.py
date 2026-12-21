from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from cmipget.discovery.cloud import validate_zstore
from cmipget.jobs.journal import writer_lock
from cmipget.models import (
    CloudStoreRecord,
    Layout,
    parse_year_range,
)
from cmipget.planning.layout import resolve_cloud_dest_path
from cmipget.validation.checksum import compute_sha256
from cmipget.validation.manifest import write_cloud_manifest_entry


class CloudUnavailableError(RuntimeError):
    """Raised when cloud Zarr dependencies (cmipget[cloud]) are missing."""


_NETCDF_SAFE_ENCODING_KEYS = frozenset(
    {"dtype", "_FillValue", "scale_factor", "add_offset", "units", "calendar"}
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
                    raise ValueError(f"No timesteps matched years={years!r} in {store.zstore}")
            for var in out_ds.variables.values():
                for key in list(var.encoding):
                    if key not in _NETCDF_SAFE_ENCODING_KEYS:
                        var.encoding.pop(key, None)
            out_ds.to_netcdf(tmp_path, engine="h5netcdf")
        finally:
            orig_ds.close()
        with writer_lock(out_root):
            os.replace(tmp_path, dest)
            tmp_path = None
            size_bytes = dest.stat().st_size
            sha256 = compute_sha256(dest)
            source_tag = f"cloud_zarr_{store.provider}"
            note = (
                "Materialized from cloud Zarr; SHA-256 is local export digest, not ESGF original."
            )
            manifest_path = write_cloud_manifest_entry(
                out_root,
                store=store,
                dest=dest,
                size_bytes=size_bytes,
                sha256=sha256,
                source=source_tag,
                note=note,
            )
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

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
