"""Browser smoke test. Install Playwright and its Chromium browser to run locally."""

import json
from pathlib import Path

from playwright.sync_api import sync_playwright

PAGE = Path(__file__).resolve().parents[2] / "docs/cmipget_overview.html"


def check(browser, width, lang):
    page = browser.new_page(viewport={"width": width, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{PAGE.as_uri()}?lang={lang}")
    for language in (lang, "en" if lang == "zh" else "zh"):
        assert page.locator("html").get_attribute("lang").startswith(language)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.evaluate("""[...document.querySelectorAll('a[href^="#"]')]
             .every(a => document.getElementById(a.hash.slice(1)))""")
        assert page.locator("#matrix i").count() == 104
        for i, count in enumerate(["1,959", "2,001", "2,007", "2,020", "2,028", "2,031"]):
            page.locator("#stage").fill(str(i))
            assert page.locator("#run-count").inner_text() == count
        assert page.locator("#matrix i.open").count() == 0
        page.evaluate("""Object.defineProperty(navigator, 'clipboard', {
          configurable:true, value:{writeText:async text=>{window.copied=text}}
        })""")
        for i, button in enumerate(page.locator("#choices button").all()):
            button.click()
            code = page.locator("#code").text_content()
            if i == 0:
                assert code.startswith("cmipget plan")
            if i == 1:
                compile(code, "overview", "exec")
            if i == 2:
                assert json.loads(code)["mcpServers"]["cmipget"]["args"] == ["cmipget", "mcp"]
            page.locator("#copy").click()
            assert page.evaluate("window.copied") == code
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("#install").click()
        assert page.evaluate("window.copied") == "pip install cmipget"
        page.locator("#lang").click()
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as p:
        chromium = p.chromium.launch()
        for width in (320, 390, 768, 820, 1280, 1440):
            check(chromium, width, "zh" if width < 800 else "en")
            print(f"{width}px OK")
        chromium.close()
