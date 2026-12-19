#!/usr/bin/env python3
from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from host_sync.doctor import diagnose, format_report  # noqa: E402


class TestDoctor(unittest.TestCase):
    def test_reports_each_missing_tool_with_what_needs_it(self) -> None:
        present = {"gitleaks", "node", "sandbox-exec"}
        checks = diagnose(which=lambda name: f"/bin/{name}" if name in present else None, platform="darwin",
                          repo_dir=pathlib.Path("/nonexistent"))
        by_name = {c.name: c for c in checks}
        self.assertTrue(by_name["gitleaks"].ok)
        self.assertFalse(by_name["semgrep"].ok)
        self.assertIn("semgrep-runner", by_name["semgrep"].needed_by)
        self.assertFalse(by_name["shellcheck"].ok)
        self.assertTrue(by_name["sandbox"].ok)
        report = format_report(checks)
        self.assertIn("MISSING  semgrep", report)
        self.assertIn("ok       gitleaks", report)

    def test_tsc_in_the_checkout_counts(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tsc = pathlib.Path(td) / "node_modules" / ".bin" / "tsc"
            tsc.parent.mkdir(parents=True)
            tsc.write_text("")
            checks = diagnose(which=lambda name: None, platform="darwin", repo_dir=pathlib.Path(td))
            self.assertTrue(next(c for c in checks if c.name == "tsc").ok)

    def test_sandbox_is_missing_off_macos(self) -> None:
        checks = diagnose(which=lambda name: f"/bin/{name}", platform="linux")
        sandbox = next(c for c in checks if c.name == "sandbox")
        self.assertFalse(sandbox.ok)
        self.assertIn("macOS", sandbox.detail)

    def test_cli_exits_nonzero_only_when_something_is_missing(self) -> None:
        res = subprocess.run([sys.executable, str(SCRIPTS / "sync-host.py"), "--doctor"], text=True, capture_output=True)
        self.assertIn(res.returncode, (0, 1), res.stderr)
        self.assertEqual(res.returncode == 1, "MISSING" in res.stdout, res.stdout)


if __name__ == "__main__":
    unittest.main()
