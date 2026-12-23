"""Build the single-file demo with the same markup, styles and views as the local app."""

import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PREVIEW = ROOT / "docs/download_preview.html"


def build() -> str:
    # Pages builds run without the package's network and science dependencies.
    assemble = runpy.run_path(str(ROOT / "src/cmipget/web/assets.py"))["static_assets"]
    demo = Path(__file__).with_name("preview_api.js").read_text(encoding="utf8")
    assets = assemble(demo_api=demo)
    html = assets["/"][0]
    css = assets["/center.css"][0]
    js = assets["/center.js"][0]
    if "</script" in js.lower() or "</style" in css.lower():
        raise ValueError("Unexpected closing tag in preview asset")
    html = html.replace(
        '<link rel="stylesheet" href="/center.css" />',
        '<meta http-equiv="Content-Security-Policy" '
        """content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; """
        """script-src 'unsafe-inline'; connect-src 'none'; form-action 'none'">
    <style>#status { display: none; }
""" + css + "</style>",
    ).replace('    <script defer src="/center.js"></script>', "")
    html = html.replace("cmipget · Workspace", "cmipget · 下载中心预览")
    html = html.replace(
        '<small class="product-name">cmipget</small>',
        '<small class="product-name" data-en="Offline demo · Simulated data">'
        "离线演示 · 模拟数据</small>",
    )
    return html.replace(
        "</body>",
        f"""<script>
(() => {{
"use strict";
{js}
el("language").onclick = () => location.search = english ? "?lang=zh" : "?lang=en";
}})();
</script>
  </body>""",
    )


if __name__ == "__main__":
    PREVIEW.write_text(build(), encoding="utf8")
