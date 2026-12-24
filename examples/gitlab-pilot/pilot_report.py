"""Write the bounded browser report the pilot browser job uploads.

The pilot browser check runs Playwright inside a disposable DinD service and
records ``playwright/report/index.html`` together with ``playwright/report/data``
as additional artifact paths. The admission limits described in
docs/plans/136-gitlab-research.md count every entry of the uploaded archive, so
the reporter keeps the report to one HTML document plus a small fixed set of JSON
rows instead of one file per test.
"""

import html
import json
from pathlib import Path

INDEX = "index.html"
DATA = "data"
RESULT = "results.json"
MAX_SUITES = 64


def write_report(target: Path, suites: list) -> Path:
    """Write one HTML page and one JSON payload, returning the page path."""
    if not 1 <= len(suites) <= MAX_SUITES:
        msg = f"suites must number between 1 and {MAX_SUITES}"
        raise ValueError(msg)
    data = target / DATA
    data.mkdir(parents=True, exist_ok=True)
    rows = [{"name": str(item["name"]), "passed": int(item["passed"])} for item in suites]
    (data / RESULT).write_text(json.dumps({"suites": rows}, sort_keys=True) + "\n")
    figures = "".join(
        f"<li>{html.escape(row['name'])}: {row['passed']} passed</li>" for row in rows
    )
    page = target / INDEX
    page.write_text(f"<!doctype html><title>Quality Graph browser report</title><ul>{figures}</ul>")
    return page


def read_report(target: Path) -> list:
    """Read back the JSON rows the browser job published."""
    payload = json.loads((target / DATA / RESULT).read_text())
    return payload["suites"]
