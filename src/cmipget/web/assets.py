"""Shared local and standalone dashboard assets."""

from pathlib import Path


def static_assets(*, demo_api: str | None = None) -> dict[str, tuple[str, str]]:
    """Assemble the fixed asset list once, without a Node build or user-supplied paths."""
    root = Path(__file__).with_name("static")
    scripts = (
        "api",
        "state",
        "i18n",
        "components",
        "views/queue",
        "views/transfers",
        "navigation",
        "views/library",
        "views/plan",
        "views/settings",
        "views/search",
        "app",
    )
    styles = ("tokens", "layout", "components", "responsive", "forms", "workspace")
    return {
        "/": ((root / "index.html").read_text(encoding="utf8"), "text/html"),
        "/center.js": (
            "\n".join(
                demo_api
                if name == "api" and demo_api is not None
                else (root / "js" / f"{name}.js").read_text(encoding="utf8")
                for name in scripts
            ),
            "text/javascript",
        ),
        "/center.css": (
            "\n".join((root / "css" / f"{name}.css").read_text(encoding="utf8") for name in styles),
            "text/css",
        ),
    }
