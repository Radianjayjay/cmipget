"""Check the standalone dashboard in Chromium with Playwright installed."""

from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright

PAGE = Path(__file__).resolve().parents[2] / "docs/download_preview.html"


def check(browser, path, lang):
    page = browser.new_page()
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda r: errors.append(r.url) if not r.url.startswith("file:") else None)
    page.goto(f"{path.as_uri()}?lang={lang}")
    assert page.locator("#title").inner_text() == ("首页" if lang == "zh" else "Home")
    # Recreate a full recent-jobs list with three different action counts.
    for _ in range(2):
        page.locator("#nav-issues").click()
        page.locator(".jobRow .primary").first.click()
        page.locator("#nav-home").click()
    rows = page.locator("#jobs .jobRow")
    assert rows.count() == 5
    for width in (1440, 1200, 1081, 1080, 1024, 820, 720, 421, 420, 390, 320):
        page.set_viewport_size({"width": width, "height": 980})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (lang, width)
        edges = rows.evaluate_all("""rows => rows.map(row => {
            const bounds = selector => row.querySelector(selector).getBoundingClientRect();
            const bar = bounds('progress');
            const badge = bounds('.badge');
            const years = row.querySelector('.jobYears');
            if (!years || years.getClientRects().length !== 1) throw Error('Split date range');
            const statusEdge = innerWidth > 420 && innerWidth <= 1080 ? badge.right : badge.left;
            return [bar.left, bar.right, statusEdge, bounds('nav').right];
        })""")
        for name, values in zip(
            ("start", "end", "status", "actions"), zip(*edges, strict=True), strict=True
        ):
            assert max(values) - min(values) <= 1, (lang, width, name, values)
    page.locator("#nav-queue").click()
    page.locator("#pauseAll").click()
    assert rows.count() == page.locator("#jobs .badge.paused").count() == 3
    page.locator("#resumeAll").click()
    assert page.locator("#jobs .badge.running").count() == 3
    page.locator(".jobLink").first.click()
    for status in ("paused", "running"):
        page.locator("#controls button").first.click()
        page.locator("#jobName ." + status).wait_for()
    page.locator("#more").click()
    assert page.locator("#advanced").is_visible()
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with TemporaryDirectory() as directory, sync_playwright() as pw:
        standalone = Path(directory) / "preview.html"
        standalone.write_bytes(PAGE.read_bytes())
        browser = pw.chromium.launch()
        for lang in ("zh", "en"):
            check(browser, standalone, lang)
        browser.close()
