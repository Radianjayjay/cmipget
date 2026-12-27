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

_OPTIONS = frozenset(
    "rate_limit_kib concurrency segment_count segmented recovery_rounds keep_awake".split()
)
_QUERY_FIELDS = frozenset(
    "project source_id experiment_id variable_id frequency years "
    "variant_label grid_label table_id branding_suffix region one_member".split()
)
_PLAN_EXCLUDE = {
    "globus_urls": True, "kerchunk_urls": True, "routes": True,
    "files": {"__all__": {"urls", "local_source_path"}},
}
_HISTORY_SQL = (
    "SELECT CAST(ts/10 AS INTEGER)*10,sum(received)/1e7 "
    "FROM samples WHERE ts>? GROUP BY 1 ORDER BY 1"
)


def _check(ok: bool, msg: str):
    if not ok:
        raise ValueError(msg)


def replay(root: Path, offset: int):
    log, events = journal_path(root).with_name("events.jsonl"), []
    if not log.exists():
        return events, 0
    with log.open("rb") as stream:
        size = log.stat().st_size
        if offset == 0 and size > 131_072:
            stream.seek(size - 131_072 - 1)
            stream.readline()
            offset = stream.tell()
        else:
            stream.seek(0 if offset > size else max(0, offset))
        for _ in range(200):
            if not (line := stream.readline()).endswith(b"\n"):
                break
            offset = stream.tell()
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events, offset


def _stamp(path: Path):
    try:
        st = path.stat()
        return st.st_ino, st.st_size, st.st_mtime_ns
    except FileNotFoundError:
        return None


def snapshot(
    scope: Path | None, job_id: str, offset: int, page: int | None = None, revision: str = "",
    *, summary=False, home=False, advanced=True,
):
    jobs = [j for j in list_jobs(cached=True) if not scope or Path(j.output_dir).resolve() == scope]
    root = scope
    if job_id:
        job = next((j for j in jobs if j.job_id == job_id), None)
        _check(job is not None, "Job outside dashboard scope")
        root = Path(job.output_dir)
    totals = None
    if home:
        active = sum(j.status in ("queued", "paused", "running") for j in jobs)
        done = sum(j.status == "completed" for j in jobs)
        rate = sum(j.session_bps for j in jobs if j.status == "running")
        totals, jobs = dict(active=active, done=done, issues=len(jobs) - active - done,
                            rate=rate), jobs[:5]
    result = dict(
        jobs=[j.model_dump(mode="json", exclude={"plan_path", "report_path"}) for j in jobs],
        events=[], offset=0, history=[], data=None, server_time=int(time.time()),
        **({"totals": totals} if home else {}),
    )
    if summary or home:
        root = None
    if page is not None:
        stamps = []
        if root:
            db = journal_path(root)
            stamps = [_stamp(p) for p in (
                db, Path(f"{db}-wal"), db.with_name("events.jsonl"), default_host_stats_path()
            )]
        # Expire even unchanged snapshots to age out stalled streams and chart history.
        key = (summary, totals, advanced, job_id, page, result["jobs"], stamps,
               int(time.time() // 30))
        token = hashlib.blake2s(repr(key).encode(), digest_size=12).hexdigest()
        if revision == token and (not advanced or not root or not stamps[2]
                                  or stamps[2][1] == offset):
            return {"unchanged": True, "server_time": int(time.time())}
        result["revision"] = token
    if root and journal_path(root).is_file():
        data = result["data"] = _diagnose(root, page, advanced=advanced)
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
            result["history"] = [list(r) for r in db.execute(_HISTORY_SQL, (time.time() - 1800,))]
    return result


def make_workspace(scope: Path | None):
    """Keep approval state and its lock private to one dashboard instance."""
    output, plans, lock = scope or Path("cmip_data").resolve(), {}, Lock()

    def preview(plan, key):
        return dict(
            plan=plan.model_dump(mode="json", exclude=_PLAN_EXCLUDE), plan_id=key,
            stage=plans.get(key, "review"),
            reason=plan.confirmation_reason() if plan.exceeds_limit else "",
        )

    def workspace(payload):
        action = payload.get("action")
        _check(isinstance(action, str), "Expected an action")
        if action == "space":
            return dict(free_bytes=_free_disk_bytes(output))
        if action == "settings":
            cfg = operations.settings()
            if (vals := payload.get("values")) is not None:
                _check(isinstance(vals, dict) and vals.keys() <= _OPTIONS, "Unsupported settings")
                cfg = DownloadConfig.model_validate({**cfg.model_dump(), **vals}, strict=True)
                operations.save_settings(cfg)
            return dict(output=str(output), free_bytes=_free_disk_bytes(output),
                        version=__version__, values=cfg.model_dump(include=_OPTIONS))
        if action == "plan":
            raw = payload.get("query")
            ok = isinstance(raw, dict) and raw.keys() <= _QUERY_FIELDS and all(
                isinstance(v, str) or (k == "one_member" and isinstance(v, bool))
                for k, v in raw.items()
            )
            _check(ok, "Invalid search fields")
            _check(isinstance(raw.get("one_member", False), bool), "Invalid member selection")
            q = Query.model_validate(raw)
            _check(bool(q.variable_id and q.experiment_id), "Variable and experiment required")
            try:
                node_pref = operations.settings().node
            except ValueError:
                node_pref = "auto"
            plan = CMIPClient(node=node_pref).plan_sync(
                q, output, max_total_gb=10
            )
            key = operations.freeze(plan) if plan.files else None
            if key:
                with lock:
                    stage = plans.pop(key, "review")
                    if len(plans) >= 128:
                        plans.pop(next(iter(plans)))
                    plans[key] = stage
            return preview(plan, key)
        if action == "inspect":
            key = payload.get("plan_id")
            with lock:
                _check(isinstance(key, str) and key in plans, "Unknown plan")
                plans[key] = plans.pop(key)
                saved_plan = refresh_space(operations.saved(key)[0])
            return preview(saved_plan, key)
        if action in ("approve", "run"):
            key = payload.get("plan_id")
            with lock:
                _check(isinstance(key, str) and key in plans,
                       "Review the plan in this session first")
                plan, _ = operations.saved(key)
                blocker = transfer_blocker(refresh_space(plan))
                ok_dir = Path(plan.output_dir) == output and not plan.warnings
                _check(ok_dir and blocker != "insufficient_disk_space",
                       "Resolve plan warnings or disk space first")
                _check(bool(plan.files_to_download), "No files to download")
                if action == "approve":
                    yes = payload.get("confirm_large") is True
                    _check(blocker != "confirmation_required" or yes,
                           f"confirmation_required: {plan.confirmation_reason()}")
                    _check(plans[key] == "review", "Plan already approved or started")
                    operations.saved(key, approve=True, yes=yes)
                    plans[key] = "approved"
                    return dict(approved=True)
                _check(plans[key] == "approved", "Approval required")
                job = operations.run_saved(key)
                plans[key] = "started"
                return dict(job_id=job.job_id)
        root, approved_id = output, None
        if payload.get("job"):
            _check(isinstance(payload["job"], str), "Invalid job")
            sel = get_job(payload["job"])
            root = Path(sel.output_dir).resolve()
            _check(not scope or root == scope, "Job outside dashboard scope")
            if action == "report" and payload.get("scope") == "plan":
                approved_id = sel.authorization.get("approved_id")
        if action == "report" and payload.get("scope") == "plan":
            _check(bool(approved_id), "Select a job with an approved plan")
        if action == "verify":
            return verify_manifest(root).model_dump(mode="json")
        if action == "versions":
            return CMIPClient().audit_sync(root).model_dump(mode="json")
        if action == "science":
            d = scientific_audit(root)
            return dict(data=d, html=render(d) if "coverage" in d else None)
        if action == "report":
            d = report(root, approved_id)
            return dict(data=d, html=render_report(d, "html"), csv=render_report(d, "csv"))
        if action == "snapshot":
            return dict(html=render(diagnose(root)))
        if action == "doctor":
            return asyncio.run(doctor(output))
        raise ValueError("Unknown action")

    return workspace
