from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from cmipget.models import (
    DatasetRecord,
    DownloadConfig,
    DownloadPlan,
    FileAsset,
    PlannedFile,
    Query,
    SearchResult,
)
from cmipget.output.exporter import export_plan
from cmipget.planning.layout import resolve_dest_path
from cmipget.planning.planner import build_plan
from cmipget.transfer.scheduler import download_plan
from cmipget.validation.verify import verify_manifest
from tests.fixtures.http_server import _make_dataset, _RangeFixtureServer


def test_layout_guards_merge_urls_and_manifest_containment(tmp_path: Path) -> None:
    ds = _make_dataset("http://example/a.nc", b"abc", "tas_mon_200001-201412.nc")
    asset = ds.files[0]
    assert (
        resolve_dest_path(tmp_path, "flat", ds, asset)
        == (tmp_path / "tas_mon_200001-201412.nc").resolve()
    )
    assert "historical/tas/M1" in str(resolve_dest_path(tmp_path, "compact", ds, asset))
    assert "MIP-DRS7/CMIP7" in str(resolve_dest_path(tmp_path, "drs", ds, asset))

    for bad_path in ("../../etc/passwd", "subdir/bad\nname.nc"):
        bad_asset = asset.model_copy(update={"local_path": bad_path})
        with pytest.raises(ValueError):
            resolve_dest_path(tmp_path, "drs", ds, bad_asset)

    # Duplicate destination merges mirror URLs; verify_existing=False does not skip if size is None
    q = Query(project="cmip7")
    ds_m1 = _make_dataset("https://m1.example/a.nc", b"abc", "tas_mon_200001-201412.nc")
    ds_m2 = _make_dataset("https://m2.example/a.nc", b"abc", "tas_mon_200001-201412.nc")
    plan_merged = build_plan(
        q,
        SearchResult(query=q, total_matched=2, returned=2, datasets=[ds_m1, ds_m2]),
        tmp_path / "m",
        layout="flat",
    )
    assert len(plan_merged.files) == 1
    assert plan_merged.files[0].urls == ["https://m1.example/a.nc", "https://m2.example/a.nc"]

    nosize_ds = ds.model_copy(update={"files": [asset.model_copy(update={"size_bytes": None})]})
    existing_dest = resolve_dest_path(tmp_path / "nosize", "flat", nosize_ds, nosize_ds.files[0])
    existing_dest.parent.mkdir(parents=True, exist_ok=True)
    existing_dest.write_bytes(b"stale")
    plan_nosize = build_plan(
        q,
        SearchResult(query=q, total_matched=1, returned=1, datasets=[nosize_ds]),
        tmp_path / "nosize",
        layout="flat",
        verify_existing=False,
    )
    assert plan_nosize.files[0].status == "download"

    # verify_manifest refuses paths escaping output directory
    bad_manifest = tmp_path / "bad_m" / "manifest.json"
    bad_manifest.parent.mkdir()
    bad_manifest.write_text(
        json.dumps({"version": 1, "files": {"/etc/passwd": {"filename": "passwd"}}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="escapes output directory"):
        verify_manifest(bad_manifest)


def test_export_rejects_newline_injection(tmp_path: Path) -> None:
    q = Query(project="cmip7")
    evil_plan = DownloadPlan(
        query=q,
        output_dir=str(tmp_path),
        layout="flat",
        total_files=1,
        files_to_download=1,
        files_skipped=0,
        total_bytes=10,
        bytes_to_download=10,
        free_disk_bytes=1000,
        disk_ok=True,
        exceeds_limit=False,
        files=[
            PlannedFile(
                dataset_id="ds1",
                project="cmip7",
                filename="a.nc",
                dest_path=str(tmp_path / "a.nc"),
                urls=["https://example.org/a.nc\n  dir=/tmp/evil"],
            )
        ],
    )
    with pytest.raises(ValueError, match="Unsafe URL"):
        export_plan(evil_plan, "aria2c")


@pytest.mark.asyncio
async def test_incremental_manifest_and_on_file_complete(tmp_path: Path) -> None:
    payloads = {"/a.nc": b"alpha-" * 128, "/b.nc": b"bravo-" * 128, "/c.nc": b"charlie-" * 128}
    q = Query(project="cmip7")
    with _RangeFixtureServer(payloads) as srv:
        ds = DatasetRecord(
            id="ds-inc",
            project="cmip7",
            files=[
                FileAsset(
                    filename=p[1:],
                    href=f"{srv.base_url}{p}",
                    size_bytes=len(d),
                    sha256=hashlib.sha256(d).hexdigest(),
                )
                for p, d in payloads.items()
            ],
        )
        sr = SearchResult(query=q, total_matched=1, returned=1, datasets=[ds])
        out1 = tmp_path / "inc1"
        seen_counts: list[int] = []

        def on_done(res) -> None:
            m = json.loads((out1 / "manifest.json").read_text(encoding="utf-8"))
            assert res.filename in m["files"]
            seen_counts.append(len(m["files"]))

        rep = await download_plan(
            build_plan(q, sr, out1, layout="flat"),
            DownloadConfig(concurrency=1),
            on_file_complete=on_done,
        )
        assert rep.downloaded == 3 and seen_counts == [1, 2, 3]

        out2 = tmp_path / "inc2"
        calls = 0

        async def abort_second(_res) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("abort")

        with pytest.raises(RuntimeError, match="abort"):
            await download_plan(
                build_plan(q, sr, out2, layout="flat"),
                DownloadConfig(concurrency=1),
                on_file_complete=abort_second,
            )
        ver = verify_manifest(out2)
        assert ver.total == 2 and ver.ok == 2


@pytest.mark.asyncio
async def test_readability_validator_failover_unavailable_and_cmd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    import types

    from cmipget.output.postprocess import (
        ValidationResult,
        make_command_validator,
        validate_netcdf_file,
    )

    bad, good = b"BAD-NC-" * 64, b"GOOD-NC-" * 64
    fname = "tos_Oday_M1_historical_r1i1p1f1_gn_20000101-20001231.nc"
    q = Query(project="cmip6")

    with _RangeFixtureServer({f"/m1/{fname}": bad, f"/m2/{fname}": good}) as srv:
        ds = DatasetRecord(
            id="ds-v",
            project="cmip6",
            variable_id="tos",
            files=[
                FileAsset(
                    filename=fname,
                    href=f"{srv.base_url}/m1/{fname}",
                    alternate_urls=[f"{srv.base_url}/m2/{fname}"],
                    size_bytes=len(good),
                )
            ],
        )
        out_fo = tmp_path / "val_fo"
        plan = build_plan(
            q,
            SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
            out_fo,
            layout="flat",
        )

        def check_val(p: Path, var: str | None) -> ValidationResult:
            assert var == "tos"
            return ValidationResult(
                "corrupt" if p.read_bytes() == bad else "ok",
                "bad bytes" if p.read_bytes() == bad else None,
            )

        rep = await download_plan(plan, DownloadConfig(max_retries=0), validator=check_val)
        assert rep.downloaded == 1 and rep.results[0].url_used == f"{srv.base_url}/m2/{fname}"
        assert rep.results[0].readability == "ok" and (out_fo / fname).read_bytes() == good

        # Missing optional NetCDF readers -> "unavailable", never deletes or fails SHA-256 file
        monkeypatch.setattr(
            importlib, "import_module", lambda name: (_ for _ in ()).throw(ImportError(name))
        )
        out_u = tmp_path / "val_unavail"
        ds_sha = _make_dataset(f"{srv.base_url}/m2/{fname}", good, fname)
        rep_u = await download_plan(
            build_plan(
                q,
                SearchResult(query=q, total_matched=1, returned=1, datasets=[ds_sha]),
                out_u,
                layout="flat",
            ),
            DownloadConfig(validate_netcdf=True),
        )
        assert rep_u.downloaded == 1 and rep_u.results[0].readability == "unavailable"
        assert (out_u / fname).read_bytes() == good
        ver_u = verify_manifest(out_u, validate_netcdf=True)
        assert ver_u.ok == 1 and ver_u.failed == 0 and ver_u.results[0].readability == "unavailable"

        # xarray without IO backend -> "unavailable" (not "corrupt")
        monkeypatch.undo()
        fake_xr = types.ModuleType("xarray")
        fake_xr.open_dataset = lambda *_a, **_kw: (_ for _ in ()).throw(  # type: ignore[attr-defined]
            ValueError("did not find a match in any of xarray's currently installed IO backends")
        )
        real_import = importlib.import_module
        monkeypatch.setattr(
            importlib,
            "import_module",
            lambda n: (
                (_ for _ in ()).throw(ImportError(n))
                if n in ("netCDF4", "h5netcdf")
                else (fake_xr if n == "xarray" else real_import(n))
            ),
        )
        assert validate_netcdf_file(out_u / fname, "tos").status == "unavailable"
        monkeypatch.undo()

        ver_bad = verify_manifest(
            out_u, validator=lambda _p, _v: ValidationResult("corrupt", "bad")
        )
        assert ver_bad.failed == 1 and ver_bad.results[0].status == "corrupt"

        py, sample = sys.executable, out_u / fname
        ok_code = "import sys; sys.exit(0 if sys.argv[2] == 'tas' else 1)"
        assert (
            make_command_validator(f'"{py}" -c "{ok_code}" {{path}} {{variable}}')(
                sample, "tas"
            ).status
            == "ok"
        )
        assert (
            make_command_validator(f'"{py}" -c "import sys; sys.exit(2)"')(sample, None).status
            == "corrupt"
        )
        assert (
            make_command_validator("definitely-missing-cmipget-validator")(sample, None).status
            == "unavailable"
        )
        imp_code = "import sys; sys.stderr.write('ModuleNotFoundError: x\\n'); sys.exit(1)"
        assert make_command_validator(f'"{py}" -c "{imp_code}"')(sample, None).status == (
            "unavailable"
        )


@pytest.mark.asyncio
async def test_failed_manifest_flush_releases_client_and_journal(tmp_path, monkeypatch):
    import httpx

    from cmipget.transfer import scheduler
    from tests.fixtures.plans import DATA, plan

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=DATA))
    )
    cfg = DownloadConfig(persist_host_stats=False)
    request = plan(tmp_path)

    def fail_write(*args):
        raise OSError("manifest unavailable")

    with monkeypatch.context() as patches:
        patches.setattr(scheduler, "_make_client", lambda cfg: client)
        patches.setattr(scheduler, "write_manifest", fail_write)
        with pytest.raises(OSError, match="manifest unavailable"):
            await download_plan(request, cfg)
    assert client.is_closed
    async with httpx.AsyncClient() as borrowed:
        report = await download_plan(request, cfg, http_client=borrowed)
        assert not borrowed.is_closed
    assert report.skipped == 1 and verify_manifest(tmp_path).ok == 1
