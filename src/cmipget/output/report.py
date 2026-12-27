"""Generate a portable acquisition record without publishing signed URLs."""
from __future__ import annotations

import csv
import html
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from cmipget.models import __version__
from cmipget.planning.approval import saved
from cmipget.validation.reconcile import expected_experiments
from cmipget.validation.science import scientific_audit
from cmipget.validation.verify import verify_manifest

_HTML_STYLE = (
    "body{font:15px system-ui;margin:4%}table{border-collapse:collapse}"
    "td,th{padding:10px;text-align:left;border-bottom:1px solid #ddd}th{background:#dceeed}"
)
_REC_FB = (
    ("model", "source_id"), ("variable", "variable_id"), ("experiment", "experiment_id"),
    ("member", "member"), ("grid", "grid"),
)
def report(path: Path, key: str | None = None) -> dict:
    manifest = path / "manifest.json" if path.is_dir() else path
    plan, approved = saved(key) if key else (None, False)
    if plan and Path(plan.output_dir).resolve() != manifest.resolve().parent:
        raise ValueError("Plan and manifest directories differ")
    original, checks = manifest.read_bytes(), verify_manifest(manifest)
    req = expected_experiments(plan.files) if plan else None
    science = scientific_audit(manifest, expected=req)
    if original != manifest.read_bytes():
        raise ValueError("Manifest changed during verification. Retry after transfer.")
    meta, rows = json.loads(original)["files"], {r["filename"]: r for r in science["files"]}
    records = [{
        "file": r.dest_path, "dataset": e.get("dataset_id"), "pid": e.get("pid"),
        "version": e.get("dataset_version"), "tracking": e.get("tracking_id"),
        **{k: w.get(k) or e.get(ek) for k, ek in _REC_FB},
        **{k: w.get(k) for k in ("calendar", "dimensions", "units", "start", "end")},
        "readability": r.readability, "issues": w.get("issues", []), "source": e.get("source"),
        "discovery": e.get("discovery_node"), "host": urlsplit(e.get("url_used") or "").hostname,
        "recorded": e.get("recorded_at"), "size": e.get("size_bytes"),
        "checksum_origin": e.get("checksum_origin"),
        "sha256": r.expected_sha256, "actual": r.actual_sha256, "check": r.status,
    } for r in checks.results for e, w in [(meta[r.dest_path], rows.get(r.dest_path, {}))]]
    refs = sorted({
        " · ".join(str(x) for x in (r["dataset"], r["version"], r["pid"]) if x)
        for r in records if r["dataset"] and not str(r["dataset"]).startswith(("http:", "https:"))
    })
    summary: dict = dict(
        dataset_references=refs, version=__version__, files=checks.total, verified=checks.ok,
        generated=datetime.now(timezone.utc).isoformat(), no_checksum=checks.no_checksum,
        checks_pending=checks.checks_pending, failed=checks.failed, science=science["status"],
        missing_experiments=science.get("missing_experiments"),
        mixed_members_or_grids=science.get("mixed_members_or_grids"),
    )
    if plan is not None:
        exp = {f.filename: f.sha256 for f in plan.files}
        all_names = {r.filename for r in checks.results}
        if len(exp) != len(plan.files) or len(all_names) != len(checks.results):
            raise ValueError("Ambiguous filename in plan or manifest")
        got = {r.filename: r.actual_sha256 for r in checks.results if r.status != "missing"}
        matrix: dict[tuple, dict] = {}
        for f in plan.files:
            grp = (f.source_id, f.experiment_id, f.variable_id, f.member, f.grid)
            c = matrix.setdefault(grp, dict(
                model=f.source_id, experiment=f.experiment_id, variable=f.variable_id,
                member=f.member, grid=f.grid, frequency=None, years=None,
                status="planned", expected=0, verified=0, missing=0,
            ))
            c["expected"] += 1
            c["missing"] += int(f.filename not in got)
            c["verified"] += int(bool(f.sha256) and got.get(f.filename) == str(f.sha256).lower())
        cells = list(matrix.values()) + [dict(
            model=r.get("source_id", q.get("model")),
            experiment=r.get("experiment_id", q.get("experiment")),
            variable=r.get("variable_id", q.get("variable")), member=r.get("variant_label"),
            grid=r.get("grid_label"), frequency=r.get("frequency"), years=r.get("years"),
            status=q.get("status"), expected=None, verified=0, missing=None,
        ) for q in plan.coverage if q.get("status") != "ok" for r in [q.get("request", {})]]
        bad = [n for n in exp.keys() & got.keys() if exp[n] and str(exp[n]).lower() != got[n]]
        summary.update(
            matrix=cells, plan_id=key, approved=approved, coverage=plan.coverage,
            missing=sorted(exp.keys() - got.keys()), extra=sorted(got.keys() - exp.keys()),
            mismatched=bad, replay=f"cmipget run {key}" if approved else "Approval required",
        )
    ok = (
        summary["verified"] == checks.total and not checks.checks_pending
        and all(c.get("status") == "ok" for c in summary.get("coverage", []))
        and all(c["expected"] == c["verified"] for c in summary.get("matrix", []))
        and science["status"] == "ok"
        and not any(summary.get(k) for k in ("missing", "extra", "mismatched"))
    )
    summary["status"] = "ok" if ok else "review"
    return dict(summary=summary, records=records)
def render_report(data: dict, fmt: str) -> str:
    if fmt == "csv":
        buf, recs = io.StringIO(newline=""), data["records"]
        w = csv.writer(buf)
        if recs:
            w.writerow(recs[0])
        for rec in recs:
            w.writerow([
                "'" + s if isinstance(s, str) and s.lstrip().startswith(("=", "+", "-", "@")) else s
                for v in rec.values()
                for s in [json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v]
            ])
        return buf.getvalue()
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    def safe(val: object) -> str:
        s = json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else val
        raw = str("—" if s is None else s).replace("\n", " ").replace("\r", " ")
        if fmt == "markdown":
            for ch in ("\\", "|", "[", "]", "*", "_", "`"):
                raw = raw.replace(ch, "\\" + ch)
            return raw
        return html.escape(raw)
    summary, recs, web = dict(data["summary"]), data["records"], fmt == "html"
    if web:
        summary.pop("version", None)
    matrix = summary.pop("matrix", [])
    sections = [
        ("Summary", ["Field", "Value"], summary.items()),
        *([("Plan coverage", list(matrix[0]), [r.values() for r in matrix])] if matrix else []),
        *([("Files", list(recs[0]), [r.values() for r in recs])] if recs else []),
    ]
    title = "cmipget · Acquisition report"
    out = [f'<!doctype html><meta charset="utf-8"><title>{title}</title>'
           f"<style>{_HTML_STYLE}</style><h1>{title}</h1>" if web else f"# {title}"]
    for heading, fields, rows in sections:
        if web:
            hdr = "".join(f"<th>{safe(k)}</th>" for k in fields)
            out.append(f"<h2>{heading}</h2><table><tr>{hdr}</tr>")
            out.extend("<tr>" + "".join(f"<td>{safe(v)}</td>" for v in r) + "</tr>" for r in rows)
            out.append("</table>")
        else:
            sep = " | ".join("---" for _ in fields)
            out.extend(["", f"## {heading}", "", " | ".join(fields), sep])
            out.extend(" | ".join(map(safe, r)) for r in rows)
    return "\n".join(out) + "\n"
