"""Local workspace and offline transfer and scientific reports."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from threading import Lock

from cmipget import operations
from cmipget.client import CMIPClient
from cmipget.core.space import _free_disk_bytes
from cmipget.jobs.journal import _open, journal_path
from cmipget.jobs.manager import get_job, list_jobs
from cmipget.jobs.recovery import _diagnose, diagnose
from cmipget.models import DownloadConfig, Query, __version__
from cmipget.output.report import render_report, report
from cmipget.planning.approval import refresh_space, transfer_blocker
from cmipget.transfer.health import HostHealthTracker, default_host_stats_path
from cmipget.validation.diagnostics import doctor
from cmipget.validation.science import scientific_audit
from cmipget.validation.verify import verify_manifest
from cmipget.web.reports import render


def replay(root: Path, offset: int):
    log = journal_path(root).with_name("events.jsonl")
    events: list[dict] = []
    if not log.exists():
        return events, 0
    with log.open("rb") as stream:
        if offset > log.stat().st_size:
            offset = 0
        stream.seek(max(0, offset))
        for _ in range(200):
            line = stream.readline()
            if not line.endswith(b"\n"):
                break
            offset = stream.tell()
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events, offset


def _stamp(path):
    try:
        st = path.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns
    except FileNotFoundError:
        return None


def snapshot(
    scope: Path | None,
    job_id: str,
    offset: int,
    page: int | None = None,
    revision: str = "",
    *,
    summary=False,
    home=False,
    advanced=True,
):
    jobs = [
        j for j in list_jobs(cached=True) if scope is None or Path(j.output_dir).resolve() == scope
    ]
    root = scope
    if job_id:
        job = next((j for j in jobs if j.job_id == job_id), None)
        if not job:
            raise ValueError("Job outside dashboard scope")
        root = Path(job.output_dir)
    totals = None
    if home:
        active = sum(j.status in ("queued", "paused", "running") for j in jobs)
        done = sum(j.status == "completed" for j in jobs)
        totals = dict(
            active=active,
            done=done,
            issues=len(jobs) - active - done,
            rate=sum(j.session_bps for j in jobs if j.status == "running"),
        )
        jobs = jobs[:5]
    result = dict(
        jobs=[j.model_dump(mode="json", exclude={"plan_path", "report_path"}) for j in jobs],
        events=[],
        offset=0,
        history=[],
        data=None,
    )
    if home:
        result["totals"] = totals
    if summary or home:
        root = None
    if page is not None:
        stamps = []
        if root:
            db_path = journal_path(root)
            stamps = [
                _stamp(p)
                for p in (
                    db_path,
                    Path(str(db_path) + "-wal"),
                    db_path.with_name("events.jsonl"),
                    default_host_stats_path(),
                )
            ]
        # Expire even unchanged snapshots to age out stalled streams and chart history.
        key = (
            summary,
            totals,
            advanced,
            job_id,
            page,
            result["jobs"],
            stamps,
            int(time.time() // 30),
        )
        token = hashlib.blake2s(repr(key).encode(), digest_size=12).hexdigest()
        if revision == token and (
            not advanced or not root or not stamps[2] or stamps[2][1] == offset
        ):
            return {"unchanged": True}
        result["revision"] = token
    if root and journal_path(root).is_file():
        data = _diagnose(root, page, advanced=advanced)
        result["data"] = data
        if advanced:
            tracker = HostHealthTracker(persist_path=default_host_stats_path())
            tracker.load()
            hosts = {x["host"] for x in data["streams"] + data["files"] if x["host"]}
            hosts.update(data.get("host_counts", {}))
            data["hosts"] = tracker.evaluate([f"https://{h}/" for h in sorted(hosts)])
            result["events"], result["offset"] = replay(root, offset)
        else:
            result["offset"] = offset
        with _open(root) as db:
            result["history"] = [
                list(r)
                for r in db.execute(
                    "SELECT CAST(ts/10 AS INTEGER)*10,sum(received)/1e7 "
                    "FROM samples WHERE ts>? GROUP BY 1 ORDER BY 1",
                    (time.time() - 1800,),
                )
            ]
    return result


def make_workspace(scope: Path | None):
    """Keep approval state and its lock private to one dashboard instance."""
    output = scope or Path("cmip_data").resolve()
    plans: dict[str, str] = {}
    lock = Lock()
    options = {
        "rate_limit_kib",
        "concurrency",
        "segment_count",
        "segmented",
        "recovery_rounds",
        "keep_awake",
    }

    def preview(plan, key):
        data = plan.model_dump(
            mode="json",
            exclude={
                "globus_urls": True,
                "kerchunk_urls": True,
                "routes": True,
                "files": {"__all__": {"urls", "local_source_path"}},
            },
        )
        return dict(
            plan=data,
            plan_id=key,
            stage=plans.get(key, "review"),
            reason=plan.confirmation_reason() if plan.exceeds_limit else "",
        )

    def workspace(payload):
        action = payload.get("action")
        if not isinstance(action, str):
            raise ValueError("Expected an action")
        if action == "space":
            return dict(free_bytes=_free_disk_bytes(output))
        if action == "settings":
            config = operations.settings()
            values = payload.get("values")
            if values is not None:
                if not isinstance(values, dict) or not values.keys() <= options:
                    raise ValueError("Unsupported settings")
                config = DownloadConfig.model_validate(
                    {**config.model_dump(), **values}, strict=True
                )
                operations.save_settings(config)
            return dict(
                output=str(output),
                free_bytes=_free_disk_bytes(output),
                version=__version__,
                values=config.model_dump(include=options),
            )
        if action == "plan":
            fields = {
                "project",
                "source_id",
                "experiment_id",
                "variable_id",
                "frequency",
                "years",
                "variant_label",
                "grid_label",
                "table_id",
                "branding_suffix",
                "region",
                "one_member",
            }
            raw = payload.get("query")
            if (
                not isinstance(raw, dict)
                or not raw.keys() <= fields
                or not all(
                    isinstance(v, str) or (k == "one_member" and isinstance(v, bool))
                    for k, v in raw.items()
                )
            ):
                raise ValueError("Invalid search fields")
            if not isinstance(raw.get("one_member", False), bool):
                raise ValueError("Invalid member selection")
            query = Query.model_validate(raw)
            if not query.variable_id or not query.experiment_id:
                raise ValueError("Variable and experiment required")
            plan = CMIPClient().plan_sync(query, output, max_total_gb=10)
            key = operations.freeze(plan) if plan.files else None
            if key:
                with lock:
                    plans.setdefault(key, "review")
            return preview(plan, key)
        if action == "inspect":
            key = payload.get("plan_id")
            if not isinstance(key, str) or key not in plans:
                raise ValueError("Unknown plan")
            return preview(refresh_space(operations.saved(key)[0]), key)
        if action in ("approve", "run"):
            key = payload.get("plan_id")
            with lock:
                if not isinstance(key, str) or key not in plans:
                    raise ValueError("Review the plan in this session first")
                plan, _ = operations.saved(key)
                blocker = transfer_blocker(refresh_space(plan))
                if (
                    Path(plan.output_dir) != output
                    or plan.warnings
                    or blocker == "insufficient_disk_space"
                ):
                    raise ValueError("Resolve plan warnings or disk space first")
                if not plan.files_to_download:
                    raise ValueError("No files to download")
                if action == "approve":
                    if (
                        blocker == "confirmation_required"
                        and payload.get("confirm_large") is not True
                    ):
                        raise ValueError("confirmation_required: " + plan.confirmation_reason())
                    if plans[key] != "review":
                        raise ValueError("Plan already approved or started")
                    operations.saved(key, approve=True, yes=payload.get("confirm_large") is True)
                    plans[key] = "approved"
                    return dict(approved=True)
                if plans[key] != "approved":
                    raise ValueError("Approval required")
                job = operations.run_saved(key)
                plans[key] = "started"
                return dict(job_id=job.job_id)
        root = output
        approved_id = None
        if payload.get("job"):
            if not isinstance(payload["job"], str):
                raise ValueError("Invalid job")
            selected = get_job(payload["job"])
            root = Path(selected.output_dir).resolve()
            if scope and root != scope:
                raise ValueError("Job outside dashboard scope")
            if action == "report" and payload.get("scope") == "plan":
                approved_id = selected.authorization.get("approved_id")
        if action == "report" and payload.get("scope") == "plan" and not approved_id:
            raise ValueError("Select a job with an approved plan")
        if action == "verify":
            return verify_manifest(root).model_dump(mode="json")
        if action == "versions":
            return CMIPClient().audit_sync(root).model_dump(mode="json")
        if action == "science":
            data = scientific_audit(root)
            return dict(data=data, html=render(data) if "coverage" in data else None)
        if action == "report":
            data = report(root, approved_id)
            return dict(data=data, html=render_report(data, "html"), csv=render_report(data, "csv"))
        if action == "snapshot":
            return dict(html=render(diagnose(root)))
        if action == "doctor":
            return asyncio.run(doctor(output))
        raise ValueError("Unknown action")

    return workspace
