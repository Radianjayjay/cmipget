import json

from typer.testing import CliRunner

from cmipget.cli import app
from tests.fixtures.plans import plan


async def test_mcp_cancel_requires_current_scope(monkeypatch, tmp_path):
    from cmipget import CMIPClient, JobRecord
    from cmipget.mcp.tools import cancel_download_job

    job = JobRecord(
        job_id="test",
        status="running",
        created_at="now",
        updated_at="now",
        output_dir=str(tmp_path),
        total_files=1,
        plan_path="plan",
        authorization={"plan_sha256": "current"},
    )
    cancelled = []
    monkeypatch.setattr(CMIPClient, "get_job", lambda self, key: job)

    def cancel(self, key):
        cancelled.append(key)
        return job.model_copy(update={"status": "cancelled"})

    monkeypatch.setattr(CMIPClient, "cancel_job", cancel)
    assert (await cancel_download_job("test", "old"))["status"] == "review_authorization"
    assert not cancelled
    assert (await cancel_download_job("test", "current"))["job"]["status"] == "cancelled"
    assert cancelled == ["test"]


def test_plan_cli_and_config(tmp_path, monkeypatch):
    from cmipget.client import CMIPClient
    from cmipget.core.storage import default_jobs_dir
    from cmipget.operations import settings

    p = plan(tmp_path)
    p.exceeds_limit = True
    p.max_total_gb = 0
    monkeypatch.setattr(CMIPClient, "plan_sync", lambda *a, **kw: p)
    runner = CliRunner()

    def cmd(*args):
        res = runner.invoke(app, [*args, "--json"])
        return json.loads(res.stdout)

    key = cmd("plan", "create")["plan_id"]
    assert not cmd("plan", "inspect", key)["approved"]
    assert "confirmation_required" in cmd("plan", "approve", key)["error"]
    assert cmd("plan", "approve", key, "--yes")["approved"]
    path = default_jobs_dir() / ".plans" / (key + ".json")
    path.chmod(0o600)
    path.write_text("{}")
    assert "changed" in cmd("run", key)["error"]
    config = tmp_path / "config.json"
    exported = cmd("config", "export", str(config))
    assert "proxy" not in exported and "validate_cmd" not in exported
    config.write_text('{"concurrency":7}')
    assert cmd("config", "import", str(config))["concurrency"] == settings().concurrency == 7
    config.write_text('{"validate_cmd":"echo unsafe"}')
    assert cmd("config", "import", str(config))["status"] == "error"
    assert cmd("doctor", str(tmp_path), "--offline")["checks"] == []


async def test_mcp_reports_missing_approval(tmp_path):
    from cmipget.mcp.tools import run_approved_plan
    from cmipget.operations import freeze

    key = freeze(plan(tmp_path))
    result = await run_approved_plan(key)
    assert result["status"] == "approval_required" and result["plan_id"] == key


def test_cli_output_and_job_digest(tmp_path, monkeypatch):
    from types import SimpleNamespace

    runner = CliRunner()
    result = runner.invoke(app, ["doctor", str(tmp_path), "--offline"])
    assert result.exit_code == 0 and "writable: True" in result.stdout
    pretty = runner.invoke(app, ["mcp", "config"]).stdout
    compact = runner.invoke(app, ["mcp", "config", "--json"]).stdout
    assert json.loads(pretty) == json.loads(compact) and len(compact.splitlines()) == 1
    job = SimpleNamespace(authorization={"plan_sha256": "current"})
    monkeypatch.setattr("cmipget.jobs.manager.get_job", lambda _: job)
    for action in ("cancel", "pause", "resume", "retry", "priority"):
        args = ["jobs", action, "abc"] + (["high"] if action == "priority" else [])
        result = runner.invoke(app, args + ["--plan-sha256", "stale", "--json"])
        assert (
            result.exit_code == 1
            and "Review the current plan" in json.loads(result.stdout)["error"]
        )


async def test_approved_job_ids_and_export_solr(tmp_path, monkeypatch):
    from cmipget import CMIPClient, JobRecord
    from cmipget.mcp.tools import export_download_list, run_approved_plan
    from cmipget.skill_helper import show_skill

    runner = CliRunner()
    job = JobRecord(
        job_id="job123",
        status="queued",
        created_at="now",
        updated_at="now",
        output_dir=str(tmp_path),
        total_files=1,
        plan_path="plan",
    )
    monkeypatch.setattr("cmipget.operations.run_saved", lambda *a: job)
    result = json.loads(runner.invoke(app, ["run", "key", "--json"]).stdout)
    assert result["status"] == "started" and result["job"]["job_id"] == "job123"
    assert (await run_approved_plan("key"))["job_id"] == "job123"
    assert 'CLI returns `status="started"` with the ID at `job.job_id`' in show_skill()
    seen = []

    async def capture(self, query, **kwargs):
        seen.append((query.project, query.solr_search))
        return plan(tmp_path)

    monkeypatch.setattr(CMIPClient, "plan", capture)
    for enabled in (False, True):
        await export_download_list(project="cmip6", solr_search=enabled)
    assert seen == [("cmip6", False), ("cmip6", True)]
