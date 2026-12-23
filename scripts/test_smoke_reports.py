"""Check that smoke evidence from both channels is independently reported."""

import contextlib
import io
from pathlib import Path
import runpy
import tempfile
import unittest
import xml.etree.ElementTree as ET

from report_smoke_test import CASES, render


class SmokeReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.sha = "a" * 40
        (self.root / "smoke-sha").write_text(self.sha)
        self.run = {
            "conclusion": "success", "html_url": "https://example.test/actions",
            "head_sha": self.sha, "run_attempt": 1, "event": "workflow_dispatch",
        }
        self.ci_report = runpy.run_path(str(Path(__file__).with_name("ci")))["report"]

    def write_channel(self, channel, failure=False):
        root = self.root / channel
        (root / "diagnostics").mkdir(parents=True)
        suite = ET.Element("testsuite")
        for name in CASES:
            case = ET.SubElement(suite, "testcase", name=name)
            if failure and name == "rex_ssh":
                ET.SubElement(case, "failure")
        ET.ElementTree(suite).write(root / "junit.xml")
        (root / "image-id").write_text("sha256:" + "b" * 64)
        (root / "diagnostics" / "rex-ssh.log").write_text(f"<{channel} error>")

    def test_each_channel_reports_its_results_and_diagnostics(self):
        self.write_channel("stable")
        self.write_channel("preview", failure=True)
        stable, preview = render(self.root, self.run).split("#### Preview")
        self.assertIn("#### Stable", stable)
        self.assertIn("`rex_ssh` | passed", stable)
        self.assertIn("`rex_ssh` | failed", preview)
        self.assertIn("&lt;preview error&gt;", preview)
        self.assertNotIn("stable error", preview)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(self.ci_report(self.root, self.sha))

    def test_missing_channel_blocks_verification(self):
        self.write_channel("stable")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertFalse(self.ci_report(self.root, self.sha))
        self.assertIn("preview", output.getvalue())
        self.assertIn("JUnit evidence is unavailable", render(self.root, self.run))
        self.write_channel("preview")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(self.ci_report(self.root, self.sha))
