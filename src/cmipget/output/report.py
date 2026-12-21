"""Generate a portable acquisition record without publishing signed URLs."""

from __future__ import annotations

import csv
import html
import io
import json
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from cmipget.models import __version__
from cmipget.planning.approval import saved
from cmipget.validation.reconcile import expected_experiments
from cmipget.validation.science import scientific_audit
from cmipget.validation.verify import verify_manifest


def report(path: Path, key: str | None = None):
    manifest = path / "manifest.json" if path.is_dir() else path
    plan, approved = saved(key) if key else (None, False)
    if plan and Path(plan.output_dir).resolve() != manifest.resolve().parent:
        raise ValueError("Plan and manifest directories differ")
    original = manifest.read_bytes()
    checks = verify_manifest(manifest)
    science = scientific_audit(
        manifest, expected=expected_experiments(plan.files) if plan else None
    )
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
                dimensions=row.get("dimensions"),
                units=row.get("units"),
                readability=result.readability,
                start=row.get("start"),
                end=row.get("end"),
                issues=row.get("issues", []),
                source=entry.get("source"),
                discovery=entry.get("discovery_node"),
                host=urlsplit(entry.get("url_used") or "").hostname,
                recorded=entry.get("recorded_at"),
                size=entry.get("size_bytes"),
                checksum_origin=entry.get("checksum_origin"),
                sha256=result.expected_sha256,
                actual=result.actual_sha256,
                check=result.status,
            )
        )
    # Preserve catalog identifiers without fabricating citations or DOIs.
    references = sorted(
        {
            " · ".join(str(x) for x in (r["dataset"], r["version"], r["pid"]) if x)
            for r in records
            if r["dataset"] and not str(r["dataset"]).startswith(("http:", "https:"))
        }
    )
    summary = dict(
        dataset_references=references,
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
    if plan is not None:
        expected = {f.filename: f.sha256 for f in plan.files}
        present = {r.filename: r.actual_sha256 for r in checks.results}
        if len(expected) != len(plan.files) or len(present) != len(checks.results):
            raise ValueError("Ambiguous filename in plan or manifest")
        matrix: dict[tuple, dict] = {}
        for f in plan.files:
            group = (f.source_id, f.experiment_id, f.variable_id, f.member, f.grid)
            cell = matrix.setdefault(
                group,
                dict(
                    model=f.source_id,
                    experiment=f.experiment_id,
                    variable=f.variable_id,
                    member=f.member,
                    grid=f.grid,
                    frequency=None,
                    years=None,
                    status="planned",
                    expected=0,
                    verified=0,
                    missing=0,
                ),
            )
            cell["expected"] += 1
            cell["missing"] += int(f.filename not in present)
            cell["verified"] += int(
                bool(f.sha256) and present.get(f.filename) == str(f.sha256).lower()
            )
        cells = list(matrix.values())
        for req in plan.coverage:
            if req.get("status") == "ok":
                continue
            row = req.get("request", {})
            cells.append(
                dict(
                    model=row.get("source_id", req.get("model")),
                    experiment=row.get("experiment_id", req.get("experiment")),
                    variable=row.get("variable_id", req.get("variable")),
                    member=row.get("variant_label"),
                    grid=row.get("grid_label"),
                    frequency=row.get("frequency"),
                    years=row.get("years"),
                    status=req.get("status"),
                    expected=None,
                    verified=0,
                    missing=None,
                )
            )
        summary.update(
            matrix=cells,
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
            and all(c.get("status") == "ok" for c in summary.get("coverage", []))
            and all(c["expected"] == c["verified"] for c in summary.get("matrix", []))
            and science["status"] == "ok"
            and not any(summary.get(k) for k in ("missing", "extra", "mismatched"))
        )
        else "review"
    )
    return dict(summary=summary, records=records)


def render_report(data, fmt):
    if fmt == "csv":
        out_csv = io.StringIO(newline="")
        writer = csv.writer(out_csv)
        if data["records"]:
            writer.writerow(data["records"][0])
        for record in data["records"]:
            cells = []
            for value in record.values():
                if isinstance(value, (list, dict)):
                    value = json.dumps(value, ensure_ascii=False)
                if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                    value = "'" + value
                cells.append(value)
            writer.writerow(cells)
        return out_csv.getvalue()
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"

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

    summary = dict(data["summary"])
    if fmt == "html":
        summary.pop("version", None)
    matrix = summary.pop("matrix", [])
    sections: list[tuple[str, list[str], Iterable[Iterable[object]]]] = [
        ("Summary", ["Field", "Value"], summary.items())
    ]
    if matrix:
        sections.append(("Plan coverage", list(matrix[0]), [r.values() for r in matrix]))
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
