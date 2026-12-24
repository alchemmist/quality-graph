"""Exercise the report shape the pilot browser artifact paths depend on.

No browser and no container are launched here: the check writes the same on-disk
report the Playwright job publishes, so a report that would be rejected as an
artifact, or that cannot be read back, fails locally instead of in a runner.
"""

import unittest
import tempfile
from pathlib import Path

from pilot_report import read_report, write_report


class BrowserReportTests(unittest.TestCase):
    def test_report_is_one_page_plus_one_json_payload(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw)
            page = write_report(target, [{"name": "checkout", "passed": 3}])
            self.assertEqual(page.name, "index.html")
            self.assertIn("checkout", page.read_text())
            entries = sorted(path.relative_to(target).as_posix() for path in target.rglob("*"))
            self.assertEqual(entries, ["data", "data/results.json", "index.html"])
            self.assertEqual(read_report(target), [{"name": "checkout", "passed": 3}])

    def test_report_rejects_an_unbounded_suite_count(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            suites = [{"name": f"suite-{index}", "passed": 1} for index in range(65)]
            with self.assertRaises(ValueError):
                write_report(Path(raw), suites)
