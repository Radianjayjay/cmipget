"""Repository boundaries that should remain true as features move between packages."""

import ast
import re
import runpy
from graphlib import TopologicalSorter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"


def test_import_boundaries():
    adapters = {"cli", "web", "mcp", "mcp_server", "__main__"}
    graph = {}
    for path in (SOURCE / "cmipget").rglob("*.py"):
        module = ".".join(path.relative_to(SOURCE).with_suffix("").parts)
        area = module.split(".")[1]
        imports = set()
        tree = ast.parse(path.read_text(encoding="utf8"))
        for guard in ast.walk(tree):
            if (
                isinstance(guard, ast.If)
                and isinstance(guard.test, ast.Name)
                and guard.test.id == "TYPE_CHECKING"
            ):
                guard.body.clear()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.module == "cmipget":
                    names = [f"cmipget.{item.name}" for item in node.names]
                else:
                    names = [node.module or ""]
            else:
                continue
            for name in names:
                if not name.startswith("cmipget."):
                    continue
                target = name.split(".")[1]
                if area == "core":
                    assert target == "core", (module, name)
                if area not in adapters:
                    assert target not in adapters, (module, name)
                imports.add(name)
        graph[module] = imports
    list(TopologicalSorter(graph).static_order())


def test_local_doc_links():
    pages = [
        *ROOT.glob("*.md"),
        ROOT / "llms.txt",
        *(ROOT / "docs").rglob("*.md"),
        *(ROOT / "skills").rglob("*.md"),
    ]
    missing = []
    for page in pages:
        if page.name == "cmipget-download-log.md":
            continue
        for ref in re.findall(r"\]\(([^)\s]+)\)", page.read_text(encoding="utf8")):
            path = ref.split("#")[0]
            if path and ":" not in path and not (page.parent / path).exists():
                missing.append((str(page.relative_to(ROOT)), ref))
    assert not missing, missing


def test_public_pages_omit_package_release():
    static = SOURCE / "cmipget/web/static"
    for path in [*ROOT.glob("README*.md"), *(ROOT / "docs").rglob("*.html"), static / "index.html"]:
        text = path.read_text(encoding="utf8")
        assert not re.search(r"\b[vV]?\d+\.\d+\.\d+\b", text), path
        assert "pypi/v/cmipget" not in text
    for path in (static / "js").rglob("*.js"):
        assert not re.search(r"\b(?:runtime|data)\.version\b", path.read_text(encoding="utf8")), (
            path
        )


def test_html_keeps_dataset_version_and_json_keeps_package_version():
    from cmipget.output.report import render_report

    data = {"summary": {"version": "9.8.7"}, "records": [{"version": "v20261201"}]}
    page = render_report(data, "html")
    assert "9.8.7" not in page and "v20261201" in page
    assert "9.8.7" in render_report(data, "json")


def test_download_preview_is_standalone():
    page = (ROOT / "docs/download_preview.html").read_text(encoding="utf8")
    assert not re.search(r"""<(?:script|link)\b[^>]*\b(?:src|href)=(?!["']data:)""", page, re.I)
    assert '<img width="32" height="32"' in page and "data:image/png;base64," in page
    build = runpy.run_path(str(ROOT / "scripts/maintenance/sync_preview.py"))["build"]
    assert page == build(), "Run python scripts/maintenance/sync_preview.py"
    assert 'id="menu"' in page and '"首页"' in page
    assert "X-Cmipget-Key" not in page and "fetch(" not in page
