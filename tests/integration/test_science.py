import json

import pytest

from cmipget import (
    scientific_audit,
)
from cmipget.web.reports import render


@pytest.mark.parametrize("calendar", ["360_day", "noleap", "gregorian"])
@pytest.mark.parametrize(
    "experiments",
    [("historical", "ssp126"), ("historical", "scen7-m"), ("esm-hist", "esm-scen7-h-AQ")],
)
def test_science(tmp_path, calendar, experiments):
    nc = pytest.importorskip("netCDF4")
    files = {}
    for i, experiment in enumerate(experiments):
        name = f"{i}.nc"
        files[name] = {"variable_id": "tos"}
        with nc.Dataset(tmp_path / name, "w") as ds:
            ds.source_id = "M1"
            ds.experiment_id = experiment
            ds.frequency = "day"
            ds.createDimension("cell", 3)
            ds.createDimension("time", 2)
            t = ds.createVariable("time", "i4", ("time",))
            t.calendar = calendar
            t.units = "days since 2000-02-28"
            t[:] = [i * 2, i * 2 + 1]
            ds.createVariable("nav_lat", "f4", ("cell",))[:] = [1, 2, 3]
            ds.createVariable("foo", "f4", ("cell",)).standard_name = "longitude"
            v = ds.createVariable("tos", "f4", ("time", "cell"))
            v.units = "K"
            v[:] = 1
    (tmp_path / "manifest.json").write_text(json.dumps({"files": files}))
    assert scientific_audit(tmp_path)["status"] == "ok"
    with nc.Dataset(tmp_path / "1.nc", "a") as ds:
        ds["time"][:] = [3, 4]
    result = scientific_audit(tmp_path)
    assert result["status"] == "review"
    assert "gap" in result["files"][1]["issues"][0]
    assert "daily gap" in render(result)
    with nc.Dataset(tmp_path / "1.nc", "a") as ds:
        ds["time"][:] = [1, 2]
    assert "overlap" in scientific_audit(tmp_path)["files"][1]["issues"][0]


def test_science_external_local_root(tmp_path):
    nc = pytest.importorskip("netCDF4")
    pool = tmp_path / "pool"
    pool.mkdir()
    name = "tos.nc"
    with nc.Dataset(pool / name, "w") as ds:
        ds.source_id = "M1"
        ds.experiment_id = "historical"
        ds.frequency = "day"
        ds.createDimension("cell", 2)
        ds.createDimension("time", 2)
        t = ds.createVariable("time", "i4", ("time",))
        t.units = "days since 2000-01-01"
        t[:] = [0, 1]
        ds.createVariable("lat", "f4", ("cell",))[:] = [1, 2]
        ds.createVariable("lon", "f4", ("cell",))[:] = [3, 4]
        v = ds.createVariable("tos", "f4", ("time", "cell"))
        v.units = "K"
        v[:] = 1
    out = tmp_path / "private"
    out.mkdir()
    (out / "manifest.json").write_text(
        json.dumps({"files": {str(pool / name): {"variable_id": "tos"}}})
    )
    with pytest.raises(ValueError, match="Outside"):
        scientific_audit(out)
    assert scientific_audit(out, local_roots=[str(pool)])["status"] == "ok"


def test_dimensions_and_identity(tmp_path):
    nc = pytest.importorskip("netCDF4")
    files = {}
    for n in (1, 2):
        name = f"{n}.nc"
        files[name] = dict(variable_id="tas", member="r1")
        with nc.Dataset(tmp_path / name, "w") as ds:
            ds.variant_label = "r2"
            ds.frequency = "mon"
            ds.experiment_id = "historical"
            ds.source_id = "A"
            for key, size in (("lat", n), ("lon", 2), ("time", 1)):
                ds.createDimension(key, size)
                ds.createVariable(key, "i4", (key,))[:] = list(range(size))
            ds["time"].units = "days since 2001-01-01"
            ds["time"][:] = [31 * (n - 1)]
            v = ds.createVariable("tas", "f4", ("time", "lat", "lon"))
            v.units = "K"
            v[:] = 271
    (tmp_path / "manifest.json").write_text(json.dumps(dict(files=files)))
    result = scientific_audit(tmp_path)
    assert result["status"] == "review"
    issues = result["files"][1]["issues"]
    assert "non-time dimensions changed" in issues
    assert any("variant_label mismatch" in m for m in issues)
