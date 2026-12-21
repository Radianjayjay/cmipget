from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path

from cmipget.core.paths import _assert_no_symlink_components
from cmipget.models import (
    DownloadPlan,
    PlannedFile,
)
from cmipget.validation.verify import verify_manifest


def expected_experiments(files: Iterable[PlannedFile]) -> dict[str, set[str]]:
    requested: dict[str, set[str]] = {}
    for f in files:
        if f.source_id and f.experiment_id:
            requested.setdefault(f.source_id, set()).add(f.experiment_id)
    return requested


def reconcile(
    paths: Sequence[str | Path], plans: Sequence[str | Path], scientific: bool = False
) -> dict:
    """Compare frozen plans with files from independent manifests, without moving data."""
    from cmipget.validation.science import scientific_audit

    expected = {}
    for source in plans:
        document = json.loads(Path(source).expanduser().read_bytes())
        if isinstance(document, dict) and "plan_id" in document:
            document = document.get("plan")
        plan = DownloadPlan.model_validate(document)
        if len(plan.files) != plan.total_files:
            raise ValueError("Incomplete plan")
        for f in plan.files:
            if not f.sha256 or not re.fullmatch("[a-fA-F0-9]{64}", f.sha256):
                raise ValueError(f"Missing or invalid SHA-256 for {f.filename}")
            if f.filename in expected:
                raise ValueError(f"Ambiguous filename in plans: {f.filename}")
            expected[f.filename] = f
    if not expected:
        raise ValueError("Expected a nonempty frozen plan")
    roots = []
    found = set()
    extra = []
    files = {}
    for source in paths:
        p = Path(source).expanduser().resolve()
        if p.is_dir():
            p = p / "manifest.json"
        root = p.parent
        roots.append(str(root))
        data = json.loads(p.read_text(encoding="utf8"))
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            raise ValueError(f"Invalid manifest: {p}")
        for key, entry in data["files"].items():
            dest = _assert_no_symlink_components(root / key, root)
            if not isinstance(entry, dict) or dest.name != entry.get("filename", dest.name):
                raise ValueError(f"Invalid manifest entry: {key}")
            if dest.name not in expected:
                extra.append(str(dest))
                continue
            f = expected[dest.name]
            if dest.name in found or (
                entry.get("sha256") and str(entry["sha256"]).lower() != str(f.sha256).lower()
            ):
                raise ValueError(f"Duplicate or conflicting entry: {dest.name}")
            found.add(dest.name)
            files[str(dest)] = {
                **entry,
                "sha256": f.sha256,
                "size_bytes": f.size_bytes,
                "variable_id": f.variable_id,
            }
    with tempfile.TemporaryDirectory() as tmp:
        merged = Path(tmp) / "manifest.json"
        merged.write_text(json.dumps({"files": files}), encoding="utf8")
        report = verify_manifest(merged, local_roots=roots)
        requested = expected_experiments(expected.values())
        science = (
            scientific_audit(merged, local_roots=roots, expected=requested) if scientific else None
        )
    missing = sorted(expected.keys() - found)
    ok = (
        not missing
        and not extra
        and not report.checks_pending
        and report.ok == len(expected)
        and (science is None or science["status"] == "ok")
    )
    return dict(
        status="ok" if ok else "review",
        expected=len(expected),
        verified=report.ok,
        missing=missing,
        extra=extra,
        verification=report.model_dump(mode="json", exclude={"manifest_path"}),
        science=science,
    )
