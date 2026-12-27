from __future__ import annotations

import os
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

from cmipget.core.filesystem import writer_lock
from cmipget.core.paths import _assert_no_symlink_components
from cmipget.core.space import _DISK_BUFFER_BYTES, _free_disk_bytes
from cmipget.discovery.cloud import validate_zstore
from cmipget.models import CloudStoreRecord, Layout, parse_year_range
from cmipget.planning.layout import resolve_cloud_dest_path
from cmipget.transfer.errors import InsufficientDiskSpaceError
from cmipget.validation.checksum import compute_sha256
from cmipget.validation.manifest import write_cloud_manifest_entry


class CloudUnavailableError(RuntimeError): pass  # noqa: E701

_SAFE = frozenset({"dtype", "_FillValue", "scale_factor", "add_offset", "units", "calendar"})
_NOTE = "Materialized from cloud Zarr; SHA-256 is local export digest, not ESGF original."

def materialize_cloud_store(
    store: CloudStoreRecord, output_dir: str | Path, *,
    layout: Layout = "compact", years: str | None = None, proxy: str | None = None,
) -> dict[str, Any]:
    validate_zstore(store.zstore, store.provider)
    try:
        import cftime  # noqa: F401
        import fsspec  # noqa: F401
        import h5netcdf  # noqa: F401
        import xarray as xr
        import zarr  # noqa: F401

        if store.provider == "gcs":
            import gcsfs  # noqa: F401
        else:
            import s3fs  # noqa: F401
    except ImportError as exc:
        raise CloudUnavailableError(
            "Cloud NetCDF export requires optional dependencies: pip install 'cmipget[cloud]'"
        ) from exc
    yr = parse_year_range(years)
    out_root, dest = resolve_cloud_dest_path(Path(output_dir), layout, store, years=years)
    out_root.mkdir(parents=True, exist_ok=True)
    if _free_disk_bytes(out_root) <= _DISK_BUFFER_BYTES:
        raise InsufficientDiskSpaceError(
            f"Insufficient free disk space in {out_root} for cloud NetCDF export."
        )
    s3p = {"config_kwargs": {"proxies": {"http": proxy, "https": proxy}}} if proxy else {}
    opts: dict[str, Any] = (
        {"token": "anon", "session_kwargs": {"proxy": proxy} if proxy else {"trust_env": True}}
        if store.provider == "gcs" else {"anon": True, **s3p}
    )
    tmp: Path | None = None
    with writer_lock(out_root):
        _assert_no_symlink_components(dest, out_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.NamedTemporaryFile(
                dir=dest.parent, prefix=f".{dest.name}.", suffix=".part", delete=False
            ) as fh:
                tmp = Path(fh.name)
            with closing(xr.open_zarr(store.zstore, consolidated=True, storage_options=opts)) as ds:
                out = ds
                if yr is not None:
                    if "time" not in ds.coords:
                        raise ValueError(f"Cannot slice years={years!r}: no 'time' coordinate.")
                    yc = ds["time"].dt.year
                    out = ds.sel(time=(yc >= yr[0]) & (yc <= yr[1]))
                    if out.sizes.get("time", 0) == 0:
                        raise ValueError(f"No timesteps matched years={years!r} in {store.zstore}")
                est = int(getattr(out, "nbytes", 0) or 0)
                if est > 0 and _free_disk_bytes(out_root) <= est + _DISK_BUFFER_BYTES:
                    raise InsufficientDiskSpaceError(
                        f"Insufficient free disk space in {out_root}: need ~{est} B."
                    )
                for v in out.variables.values():
                    v.encoding = {k: val for k, val in v.encoding.items() if k in _SAFE}
                out.to_netcdf(tmp, engine="h5netcdf")
            _assert_no_symlink_components(dest, out_root)
            os.replace(tmp, dest)
            tmp = None
            sz, sha, src = dest.stat().st_size, compute_sha256(dest), f"cloud_zarr_{store.provider}"
            mp = write_cloud_manifest_entry(
                out_root, store=store, dest=dest, size_bytes=sz, sha256=sha, source=src, note=_NOTE
            )
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    return dict(
        filename=dest.name, dest_path=str(dest), size_bytes=sz, sha256=sha,
        source=src, zstore=store.zstore, manifest_path=str(mp), note=_NOTE,
    )
