"""Generate a portable acquisition record without publishing signed URLs."""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from cmipget.models import __version__
from cmipget.operations import saved
from cmipget.planner import verify_manifest
from cmipget.science import scientific_audit


def report(path: Path, key: str | None = None):
    manifest = path / "manifest.json" if path.is_dir() else path
    original = manifest.read_bytes()
    checks = verify_manifest(manifest)
    science = scientific_audit(manifest)
    if original != manifest.read_bytes():
        raise ValueError("Manifest changed during verification. Retry after transfer.")
    meta = json.loads(original)["files"]
    rows = {r["filename"]: r for r in science["files"]}
    records = []
    for result in checks.results:
        entry = meta[result.dest_path]
        row = rows.get(result.dest_path, {})
        records.append(
            dict(
                file=result.dest_path,
                dataset=entry.get("dataset_id"),
                pid=entry.get("pid"),
                version=entry.get("dataset_version"),
                tracking=entry.get("tracking_id"),
                model=row.get("model") or entry.get("source_id"),
                variable=row.get("variable") or entry.get("variable_id"),
                experiment=row.get("experiment") or entry.get("experiment_id"),
                member=row.get("member") or entry.get("member"),
                grid=row.get("grid") or entry.get("grid"),
                calendar=row.get("calendar"),
                start=row.get("start"),
                end=row.get("end"),
                issues=row.get("issues", []),
                source=entry.get("source"),
                discovery=entry.get("discovery_node"),
                host=urlsplit(entry.get("url_used") or "").hostname,
                recorded=entry.get("recorded_at"),
                size=entry.get("size_bytes"),
                sha256=result.expected_sha256,
                actual=result.actual_sha256,
                check=result.status,
            )
        )
    summary = dict(
        version=__version__,
        generated=datetime.now(timezone.utc).isoformat(),
        files=checks.total,
        verified=checks.ok,
        no_checksum=checks.no_checksum,
        checks_pending=checks.checks_pending,
        failed=checks.failed,
        science=science["status"],
        missing_experiments=science.get("missing_experiments"),
        mixed_members_or_grids=science.get("mixed_members_or_grids"),
    )
    if key:
        plan, approved = saved(key)
        if Path(plan.output_dir).resolve() != manifest.resolve().parent:
            raise ValueError("Plan and manifest directories differ")
        expected = {f.filename: f.sha256 for f in plan.files}
        present = {r.filename: r.actual_sha256 for r in checks.results}
        if len(expected) != len(plan.files) or len(present) != len(checks.results):
            raise ValueError("Ambiguous filename in plan or manifest")
        summary.update(
            plan_id=key,
            approved=approved,
            coverage=plan.coverage,
            missing=sorted(expected.keys() - present.keys()),
            extra=sorted(present.keys() - expected.keys()),
            mismatched=[
                n
                for n in expected.keys() & present.keys()
                if expected[n] and str(expected[n]).lower() != present[n]
            ],
            replay=f"cmipget run {key}" if approved else "Approval required",
        )
    summary["status"] = (
        "ok"
        if (
            summary["verified"] == checks.total
            and not checks.checks_pending
            and science["status"] == "ok"
            and not any(summary.get(k) for k in ("missing", "extra", "mismatched"))
        )
        else "review"
    )
    return dict(summary=summary, records=records)


def render_report(data, fmt):
    def safe(val):
        if isinstance(val, (dict, list)):
            val = json.dumps(val, ensure_ascii=False)
        text = (
            html.escape(str(val if val is not None else "—")).replace("\n", " ").replace("\r", " ")
        )
        if fmt == "markdown":
            for char in ("\\", "|", "[", "]", "*", "_", "`"):
                text = text.replace(char, "\\" + char)
        return text

    sections = [("Summary", ["Field", "Value"], data["summary"].items())]
    if data["records"]:
        sections.append(("Files", list(data["records"][0]), [r.values() for r in data["records"]]))
    title = "cmipget · Acquisition report"
    web = fmt == "html"
    out = [
        (
            f'<!doctype html><meta charset="utf-8"><title>{title}</title><style>'
            "body{font:15px system-ui;margin:4%}table{border-collapse:collapse}"
            "td,th{padding:10px;text-align:left;border-bottom:1px solid #ddd}"
            f"th{{background:#dceeed}}</style><h1>{title}</h1>"
        )
        if web
        else "# " + title
    ]
    for heading, fields, rows in sections:
        if web:
            out.append(
                "<h2>"
                + heading
                + "</h2><table><tr>"
                + "".join(f"<th>{safe(k)}</th>" for k in fields)
                + "</tr>"
            )
            out.extend(
                "<tr>" + "".join(f"<td>{safe(v)}</td>" for v in row) + "</tr>" for row in rows
            )
            out.append("</table>")
        else:
            out.extend(
                ["", "## " + heading, "", " | ".join(fields), " | ".join("---" for _ in fields)]
            )
            out.extend(" | ".join(map(safe, row)) for row in rows)
    return "\n".join(out) + "\n"
