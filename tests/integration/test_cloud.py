from __future__ import annotations

import builtins
import gzip
import io
import sys
import types
from pathlib import Path

import httpx
import pytest

from cmipget.discovery.cloud import CloudCatalogClient, validate_zstore
from cmipget.models import (
    CloudStoreRecord,
    Query,
)
from cmipget.transfer.cloud import CloudUnavailableError, materialize_cloud_store


@pytest.mark.asyncio
async def test_cloud_corrupt_cache_recovery_and_all_provider_error(tmp_path: Path) -> None:
    csv_text = (
        "activity_id,institution_id,source_id,experiment_id,member_id,table_id,variable_id,"
        "grid_label,zstore,dcpp_init_year,version\n"
        "CMIP,CCCma,CanESM5,historical,r1i1p1f1,Omon,tos,gn,"
        "gs://cmip6/ok/,,20190429\n"
        "CMIP,CCCma,CanESM5,historical,r1i1p1f1,Omon,tos,gn,"
        "gs://cmip6/ok::http://169.254.169.254/,,20200101\n"
    )
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(csv_text.encode("utf-8"))
    good_gz = buf.getvalue()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("accept-encoding") == "identity"
        return httpx.Response(200, content=good_gz)

    # Plant corrupt cache file -> search must recover cleanly instead of staying broken 24h!
    bad_cache = tmp_path / "pangeo-cmip6-gcs.csv.gz"
    bad_cache.write_bytes(b"not-valid-gzip")
    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        cloud = CloudCatalogClient(cache_dir=tmp_path, ttl_seconds=3600, http_client=client)
        res = await cloud.search(Query(project="cmip6", variable_id=["tos"]), provider="gcs")
    assert res.total_matched == 1 and res.stores[0].zstore == "gs://cmip6/ok/"

    # All requested providers failing raises RuntimeError
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(503))
    ) as err_client:
        cloud_err = CloudCatalogClient(cache_dir=tmp_path / "e", http_client=err_client)
        with pytest.raises(RuntimeError, match="Failed to query"):
            await cloud_err.search(Query(project="cmip6"), provider="gcs", refresh=True)


def test_materialize_cloud_store_zarr_v3_proxy_encoding_and_missing_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CloudStoreRecord(
        provider="gcs",
        source_id="CanESM5",
        experiment_id="historical",
        member_id="r1i1p1f1",
        table_id="Omon",
        variable_id="tos",
        grid_label="gn",
        version="20190429",
        zstore="gs://cmip6/CMIP6/CMIP/CCCma/CanESM5/historical/r1i1p1f1/Omon/tos/gn/v20190429/",
        https_url="https://storage.googleapis.com/cmip6/x",
    )

    with pytest.raises(ValueError, match="Unsafe or invalid"):
        validate_zstore("gs://cmip6/x::http://169.254.169.254/", "gcs")

    # Happy path with fake Zarr v3-style xarray/cftime/h5netcdf modules (direct open_zarr URL!)
    recorded: dict[str, object] = {}

    class _FakeTimeCoord:
        def __init__(self, years: list[int]) -> None:
            self.dt = types.SimpleNamespace(year=years)

    class _FakeVar:
        def __init__(self) -> None:
            self.encoding = {
                "chunks": (12, 10, 10),
                "compressor": "blosc",
                "compressors": ("zstd",),
                "shards": (24, 10, 10),
                "serializer": "bytes",
                "dtype": "float32",
            }

    class _FakeDS:
        def __init__(self, years: list[int], *, is_root: bool = True) -> None:
            self._years = years
            self._is_root = is_root
            self.coords = {"time": _FakeTimeCoord(years)}
            self.sizes = {"time": len(years)}
            self.variables = {"tos": _FakeVar()}

        def sel(self, *, time):
            kept = [y for y, keep in zip(self._years, time, strict=True) if keep]
            return _FakeDS(kept, is_root=False)

        def __getitem__(self, key: str):
            return self.coords[key]

        def to_netcdf(self, path, engine=None):
            recorded["engine"] = engine
            recorded["remaining_keys"] = sorted(self.variables["tos"].encoding)
            Path(path).write_bytes(b"exported-nc-payload")

        def close(self) -> None:
            if self._is_root:
                recorded["closed"] = True

    class _YearMask(list):
        def __ge__(self, other: int):
            return _YearMask([x >= other for x in self])

        def __le__(self, other: int):
            return _YearMask([x <= other for x in self])

        def __and__(self, other: list[bool]):
            return [a and b for a, b in zip(self, other, strict=True)]

    class _FakeTimeWrap:
        def __init__(self, years: list[int]) -> None:
            self.dt = types.SimpleNamespace(year=_YearMask(years))

    fake_xr = types.ModuleType("xarray")

    def fake_open_zarr(zstore_url, *, consolidated=None, storage_options=None):
        recorded["zstore_url"] = zstore_url
        recorded["consolidated"] = consolidated
        recorded["storage_options"] = storage_options
        ds = _FakeDS([2000, 2005])
        ds.coords["time"] = _FakeTimeWrap([2000, 2005])
        return ds

    fake_xr.open_zarr = fake_open_zarr  # type: ignore[attr-defined]
    fake_mods = {
        k: types.ModuleType(k) for k in ("cftime", "fsspec", "h5netcdf", "zarr", "gcsfs", "s3fs")
    }
    fake_mods["xarray"] = fake_xr

    with monkeypatch.context() as mp:
        for k, mod in fake_mods.items():
            mp.setitem(sys.modules, k, mod)
        out = materialize_cloud_store(
            store, tmp_path, years="2005-2005", proxy="http://127.0.0.1:7890"
        )
        assert recorded["zstore_url"] == store.zstore
        assert recorded["storage_options"] == {
            "token": "anon",
            "session_kwargs": {"proxy": "http://127.0.0.1:7890"},
        }
        assert recorded["engine"] == "h5netcdf"
        assert recorded["remaining_keys"] == ["dtype"]
        assert recorded["closed"] is True
        assert Path(out["dest_path"]).is_file()

        with pytest.raises(ValueError, match="No timesteps matched"):
            materialize_cloud_store(store, tmp_path, years="2099-2100")

    # Missing extras test cleanly scoped
    real_import = builtins.__import__

    def fake_import(name: str, *args, **kwargs):
        if name in ("xarray", "zarr", "fsspec", "h5netcdf", "cftime", "gcsfs", "s3fs"):
            raise ImportError("missing optional cloud dep")
        return real_import(name, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(builtins, "__import__", fake_import)
        with pytest.raises(CloudUnavailableError, match="cmipget\\[cloud\\]"):
            materialize_cloud_store(store, tmp_path)
