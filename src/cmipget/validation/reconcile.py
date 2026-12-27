from __future__ import annotations

import json
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path

from cmipget.core.paths import _assert_no_symlink_components
from cmipget.models import DownloadPlan, PlannedFile
from cmipget.validation.manifest import _SHA256_RE, load_manifest
from cmipget.validation.verify import verify_manifest


def expected_experiments(files: Iterable[PlannedFile]) -> dict[str, set[str]]:
    req: dict[str, set[str]] = {}
    for f in files:
        if f.source_id and f.experiment_id:
            req.setdefault(f.source_id, set()).add(f.experiment_id)
    return req
def reconcile(
    paths: Sequence[str | Path], plans: Sequence[str | Path], scientific: bool = False
) -> dict:
    from cmipget.validation.science import scientific_audit

    expected: dict[str, PlannedFile] = {}
    for src in plans:
        doc = json.loads(Path(src).expanduser().read_bytes())
        plan = DownloadPlan.model_validate(
            doc["plan"] if isinstance(doc, dict) and "plan_id" in doc and "plan" in doc else doc
        )
        if len(plan.files) != plan.total_files:
            raise ValueError("Incomplete plan")
        for f in plan.files:
            if not f.sha256 or not _SHA256_RE.fullmatch(f.sha256):
                raise ValueError(f"Missing or invalid SHA-256 for {f.filename}")
            if f.filename in expected:
                raise ValueError(f"Ambiguous filename in plans: {f.filename}")
            expected[f.filename] = f
    if not expected:
        raise ValueError("Expected a nonempty frozen plan")
    roots, found, extra, files = [], set(), [], {}
    for src in paths:
        mp, entries = load_manifest(src)
        roots.append(str(root := mp.parent))
        for key, entry in entries.items():
            raw_p = Path(key)
            if raw_p.is_absolute() and entry.get("source") == "local_pool":
                dest = raw_p.resolve()
                roots.append(str(dest.parent))
            else:
                dest = _assert_no_symlink_components(root / key, root)
            if dest.name != entry.get("filename", dest.name):
                raise ValueError(f"Invalid manifest entry: {key}")
            if dest.name not in expected:
                extra.append(str(dest))
                continue
            f, sha = expected[dest.name], entry.get("sha256")
            if dest.name in found or (sha and str(sha).lower() != str(f.sha256).lower()):
                raise ValueError(f"Duplicate or conflicting entry: {dest.name}")
            found.add(dest.name)
            files[str(dest)] = dict(
                entry, sha256=f.sha256, size_bytes=f.size_bytes, variable_id=f.variable_id
            )
    with tempfile.TemporaryDirectory() as tmp:
        merged = Path(tmp) / "manifest.json"
        merged.write_text(json.dumps({"files": files}), encoding="utf-8")
        report = verify_manifest(merged, local_roots=roots)
        req = expected_experiments(expected.values())
        science = scientific_audit(merged, local_roots=roots, expected=req) if scientific else None
    missing = sorted(expected.keys() - found)
    ok = (not missing and not extra and not report.checks_pending
          and report.ok == len(expected) and (science is None or science["status"] == "ok"))
    return dict(
        status="ok" if ok else "review", expected=len(expected), verified=report.ok,
        missing=missing, extra=extra, science=science,
        verification=report.model_dump(mode="json", exclude={"manifest_path"}),
    )
