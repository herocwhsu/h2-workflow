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
                          repo_dir=pathlib.Path("/nonexistent"), node_version=lambda: (24, 0, 0))
        by_name = {c.name: c for c in checks}
        self.assertTrue(by_name["gitleaks"].ok)
        self.assertFalse(by_name["semgrep"].ok)
        self.assertIn("semgrep-runner", by_name["semgrep"].needed_by)
        self.assertFalse(by_name["shellcheck"].ok)
        self.assertTrue(by_name["sandbox"].ok)
        report = format_report(checks)
        self.assertIn("MISSING  semgrep", report)
        self.assertIn("ok       gitleaks", report)

    def test_node_older_than_24_is_missing(self) -> None:
        def node(version: tuple[int, int, int]):
            checks = diagnose(which=lambda name: f"/bin/{name}", platform="darwin", node_version=lambda: version)
            return next(c for c in checks if c.name == "node")

        self.assertFalse(node((22, 22, 2)).ok)
        self.assertIn("24", node((22, 22, 2)).detail)
        self.assertTrue(node((24, 24, 0)).ok)
        self.assertTrue(node((25, 0, 0)).ok)

    def test_node_missing_is_reported_without_probing_a_version(self) -> None:
        checks = diagnose(which=lambda name: None if name == "node" else f"/bin/{name}", platform="darwin",
                          node_version=lambda: self.fail("must not probe a missing node"))
        self.assertFalse(next(c for c in checks if c.name == "node").ok)

    def test_tsc_in_the_checkout_counts(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tsc = pathlib.Path(td) / "node_modules" / ".bin" / "tsc"
            tsc.parent.mkdir(parents=True)
            tsc.write_text("")
            checks = diagnose(which=lambda name: None, platform="darwin", repo_dir=pathlib.Path(td),
                              node_version=lambda: (24, 0, 0))
            self.assertTrue(next(c for c in checks if c.name == "tsc").ok)

    def test_sandbox_is_missing_off_macos(self) -> None:
        checks = diagnose(which=lambda name: f"/bin/{name}", platform="linux", node_version=lambda: (24, 0, 0))
        sandbox = next(c for c in checks if c.name == "sandbox")
        self.assertFalse(sandbox.ok)
        self.assertIn("macOS", sandbox.detail)

    def test_cli_exits_nonzero_only_when_something_is_missing(self) -> None:
        res = subprocess.run([sys.executable, str(SCRIPTS / "sync-host.py"), "--doctor"], text=True, capture_output=True)
        self.assertIn(res.returncode, (0, 1), res.stderr)
        self.assertEqual(res.returncode == 1, "MISSING" in res.stdout, res.stdout)


if __name__ == "__main__":
    unittest.main()
