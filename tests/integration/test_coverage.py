import json

import httpx
import pytest
from typer.testing import CliRunner

from cmipget import (
    DownloadConfig,
    Query,
    download_plan,
)
from cmipget.cli import app
from tests.fixtures.plans import DATA, plan


def test_reconcile_nested_manifests_and_single_json(tmp_path, monkeypatch):
    p = plan(tmp_path, 2)
    frozen = tmp_path / "plan.json"
    frozen.write_text(p.model_dump_json())
    roots = []
    for f in p.files:
        root = tmp_path / f.filename
        roots.append(str(root))
        (root / "cmip6").mkdir(parents=True)
        (root / "cmip6" / f.filename).write_bytes(DATA)
        (root / "manifest.json").write_text(
            json.dumps({"files": {"cmip6/" + f.filename: f.model_dump()}})
        )
    args = ["reconcile", "--plan", str(frozen), "--json"]
    runner = CliRunner()
    plain = runner.invoke(app, args[:-1] + roots)
    assert plain.exit_code == 0 and "2/2 verified" in plain.stdout
    result = runner.invoke(app, args + roots)
    assert result.exit_code == 0 and json.loads(result.stdout)["verified"] == 2
    frozen.write_text(
        json.dumps({"plan_id": "a" * 64, "approved": False, "plan": p.model_dump(mode="json")})
    )
    assert json.loads(runner.invoke(app, args + roots).stdout)["verified"] == 2
    partial = runner.invoke(app, args + roots[:1])
    assert partial.exit_code == 1 and json.loads(partial.stdout)["missing"] == ["1.nc"]
    (tmp_path / "1.nc" / "cmip6" / "1.nc").write_bytes(b"x" * len(DATA))
    assert json.loads(runner.invoke(app, args + roots).stdout)["verified"] == 1
    monkeypatch.setattr(
        "cmipget.cli.verify.scientific_audit", lambda *a, **kw: {"status": "review"}
    )
    review = runner.invoke(app, ["audit", roots[0], "--scientific", "--json"])
    assert review.exit_code == 1 and json.loads(review.stdout) == {"status": "review"}


def test_csv_idm_batches(tmp_path):
    import csv

    from cmipget import export_plan

    p = plan(tmp_path, 101)
    paths = export_plan(p, "idm", tmp_path / "links.txt").splitlines()
    assert len(paths) == 4
    assert len((tmp_path / "links-001.txt").read_text().splitlines()) == 100
    with (tmp_path / "links-002.txt.csv").open() as f:
        row = next(csv.DictReader(f))
    assert row["sha256"] == p.files[-1].sha256 and row["dest_path"] == p.files[-1].dest_path
    with pytest.raises(ValueError):
        export_plan(p, "idm", tmp_path / "links.txt")


async def test_requirements_rows_and_guard(tmp_path, monkeypatch):
    from cmipget import (
        CMIPClient,
        DatasetRecord,
        FileAsset,
        SearchResult,
        export_plan,
        read_requirements,
    )

    path = tmp_path / "needs.csv"
    path.write_text(
        "project,model,member,experiment,variable,frequency,years\n"
        "cmip6,M,r1,historical,tos,day,2000\n"
        "cmip6,N,r2,ssp245,sos,day,2050\n"
        "cmip6,X,r3,ssp585,tas,day,2050\n"
    )
    calls = []

    async def search(self, q):
        calls.append((q.source_id[0], q.variable_id[0], q.solr_search))
        if q.source_id == ["X"]:
            raise httpx.ReadTimeout("offline")
        ds = DatasetRecord(
            project=q.project,
            id="one",
            source_id="M",
            experiment_id="historical",
            variant_label="r1",
            variable_id="tos",
            frequency="day",
            files=[
                FileAsset(
                    filename="one.nc",
                    href="https://example.org/one.nc",
                    size_bytes=25,
                    start_year=1998,
                    end_year=2002,
                )
            ],
        )
        hits = [ds] if q.source_id == ["M"] else []
        return SearchResult(query=q, total_matched=len(hits), returned=len(hits), datasets=hits)

    monkeypatch.setattr(CMIPClient, "search", search)
    p = await CMIPClient().plan(Query(requirements=read_requirements(path)), tmp_path)
    assert [c["status"] for c in p.coverage] == ["ok", "zero", "error"]
    assert ("N", "sos", True) in calls and p.total_files == 1
    assert p.download_health == {"example.org": "unknown"}
    assert p.query.project == "cmip6" and p.files[0].replica_count == 1
    with pytest.raises(ValueError, match="coverage"):
        export_plan(p, "csv")
    with pytest.raises(ValueError, match="coverage"):
        await download_plan(p)
    path.write_text("model,model,variable,frequency\nM,M,tos,day\n")
    with pytest.raises(ValueError):
        read_requirements(path)


async def test_quarantine_and_report(tmp_path):
    from cmipget.output.report import render_report, report
    from cmipget.planning.approval import freeze

    p = plan(tmp_path)
    p.files[0].urls = ["https://example.org/0.nc?secret=hidden"]
    key = freeze(p)

    def handler(req):
        return httpx.Response(200, content=b"X" * len(DATA))

    original = tmp_path / "0.nc"
    original.write_bytes(b"preserve")
    cfg = DownloadConfig(max_retries=0, solr_fallback=False, fallback_node_lookup=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (await download_plan(p, cfg, http_client=client)).failed == 1
    assert original.read_bytes() == b"preserve"
    folder = next((tmp_path / ".cmipget/quarantine").iterdir())
    assert (folder / "payload.bad").read_bytes() == b"X" * len(DATA)
    assert "SHA-256" in (folder / "reason.json").read_text()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=DATA))
    ) as client:
        assert (await download_plan(p, cfg, http_client=client)).downloaded == 1
    assert (await download_plan(p, cfg)).skipped == 1
    data = report(tmp_path, key)
    assert data["summary"]["verified"] == 1 and not data["summary"]["missing"]
    assert "hidden" not in json.dumps(data)
    assert "<table>" in render_report(data, "html")
    assert "example.org" in render_report(data, "markdown")


def test_matrix_and_csv(tmp_path):
    import csv
    import io

    from cmipget.output.report import render_report, report
    from cmipget.planning.approval import freeze

    p = plan(tmp_path, 2)
    (tmp_path / "0.nc").write_bytes(DATA)
    meta = {
        "0.nc": dict(
            filename="0.nc", sha256=p.files[0].sha256, dataset_id="=unsafe", pid="hdl:1234"
        )
    }
    (tmp_path / "manifest.json").write_text(json.dumps(dict(files=meta)))
    result = report(tmp_path, freeze(p))
    assert result["summary"]["status"] == "review"
    (cell,) = result["summary"]["matrix"]
    assert (cell["expected"], cell["verified"], cell["missing"]) == (2, 1, 1)
    assert "Plan coverage" in render_report(result, "html")
    (row,) = csv.DictReader(io.StringIO(render_report(result, "csv")))
    assert row["dataset"] == "'=unsafe"
    assert json.loads(render_report(result, "json")) == result


async def test_missing_requirement_rows(tmp_path):
    from cmipget.discovery.requirements import search_rows
    from cmipget.models import SearchResult
    from cmipget.output.report import report
    from cmipget.planning.approval import freeze

    async def empty(q):
        return SearchResult(query=q, total_matched=0, returned=0, datasets=[])

    p = plan(tmp_path, 0)
    p.query = Query(
        project="cmip7",
        requirements=[
            dict(source_id=m, experiment_id="historical", variable_id="tos", frequency="mon")
            for m in ["M1", "M2"]
        ],
    )
    _, p.coverage = await search_rows(p.query, empty)
    (tmp_path / "manifest.json").write_text('{"files":{}}')
    rows = report(tmp_path, freeze(p))["summary"]["matrix"]
    assert [(r["model"], r["status"], r["frequency"]) for r in rows] == [
        ("M1", "zero", "mon"),
        ("M2", "zero", "mon"),
    ]


@pytest.mark.parametrize(
    "spans,status,missing,covered",
    [
        ([(1998, 2000)], "partial", [[2001, 2014]], 1),
        ([(2000, 2005), (2004, 2008), (2010, 2018)], "partial", [[2009, 2009]], 14),
        ([(2006, 2014), (1998, 2005)], "ok", [], 15),
        ([(None, None)], "unknown", [[2000, 2014]], 0),
    ],
)
async def test_required_years_are_covered(tmp_path, monkeypatch, spans, status, missing, covered):
    from cmipget import CMIPClient, DatasetRecord, FileAsset, SearchResult

    row = dict(source_id="M", experiment_id="historical", variable_id="tas", frequency="mon")

    async def search(self, q):
        assets = [
            FileAsset(
                filename=f"{i}.nc", href=f"https://example.org/{i}.nc", start_year=a, end_year=b
            )
            for i, (a, b) in enumerate(spans)
        ]
        ds = DatasetRecord(project="cmip7", id="ds", files=assets, **row)
        return SearchResult(query=q, total_matched=1, returned=1, datasets=[ds])

    monkeypatch.setattr(CMIPClient, "search", search)
    result = await CMIPClient().plan(Query(requirements=[dict(row, years="2000-2014")]), tmp_path)
    cell = result.coverage[0]
    assert cell["status"] == status
    assert cell["missing_year_ranges"] == missing
    assert cell["year_coverage"] == pytest.approx(covered / 15)
    if status != "ok":
        with pytest.raises(ValueError, match="Incomplete requirements"):
            result.check_coverage()
    else:
        result.check_coverage()
