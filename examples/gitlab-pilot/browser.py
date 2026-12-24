"""Check the Compose service from the job container and retain failure diagnostics."""

import json
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

report = Path("playwright/report")
data = report / "data"
data.mkdir(parents=True, exist_ok=True)
status = "failed"
try:
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page()
        try:
            page.goto("http://docker:8080", timeout=15000)
            expect(page.locator("h1")).to_have_text("Welcome to nginx!")
            status = "passed"
        finally:
            page.screenshot(path=data / "page.png")
            browser.close()
finally:
    (data / "results.json").write_text(json.dumps({"status": status}))
    (report / "index.html").write_text(
        f'<h1>Playwright: {status}</h1><img src="data/page.png" alt="Browser capture">'
    )
