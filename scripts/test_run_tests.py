#!/usr/bin/env python3
"""Tests for scripts/run-tests.py."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import pathlib
import tempfile
import unittest

RUN_TESTS_PATH = pathlib.Path(__file__).with_name("run-tests.py")


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_tests", RUN_TESTS_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestRunTests(unittest.TestCase):
    def _write_module(self, directory: pathlib.Path, name: str, body: str) -> None:
        (directory / f"{name}.py").write_text(body, encoding="utf-8")

    def _run_with_dir(self, tmpdir: pathlib.Path, argv: list[str], env_override: dict[str, str] | None = None) -> tuple[int, str, str]:
        runner = _load_runner()
        out = io.StringIO()
        err = io.StringIO()
        old_env = os.environ.copy()
        try:
            for k in ("H2_STRICT_TESTS", "H2_REQUIRE_TSC", "H2_REQUIRE_PI"):
                os.environ.pop(k, None)
            if env_override:
                os.environ.update(env_override)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = runner.main(argv, scripts_dir=tmpdir)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        return code, out.getvalue(), err.getvalue()

    def test_reports_skip_counts_per_module_and_deduplicated_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_alpha",
                """
import unittest
class T(unittest.TestCase):
    def test_ok(self): pass
    def test_s1(self): self.skipTest("sandbox-exec is macOS only")
    def test_s2(self): self.skipTest("sandbox-exec is macOS only")
""",
            )
            self._write_module(
                d,
                "test_beta",
                """
import unittest
class T(unittest.TestCase):
    def test_ok(self): pass
    def test_s(self): self.skipTest("kiro-cli is not installed on this host")
""",
            )
            code, out, err = self._run_with_dir(d, [])
            self.assertEqual(code, 0, err)
            self.assertRegex(out, r"ok\s+test_alpha \(3 tests, 2 skipped, \d+\.\ds\)")
            self.assertRegex(out, r"ok\s+test_beta \(2 tests, 1 skipped, \d+\.\ds\)")
            self.assertIn("2x sandbox-exec is macOS only", out)
            self.assertIn("1x kiro-cli is not installed on this host", out)

    def test_zero_matching_modules_exits_2_with_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_alpha",
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
            )
            code, _out, err = self._run_with_dir(d, ["nonexistent_filter"])
            self.assertEqual(code, 2)
            self.assertIn("nonexistent_filter", err)

    def test_strict_allows_platform_skips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_platform",
                """
import unittest
class T(unittest.TestCase):
    def test_s(self): self.skipTest("sandbox-exec is macOS only")
""",
            )
            code, out, err = self._run_with_dir(d, ["--strict"])
            self.assertEqual(code, 0, err)
            self.assertIn("1 skipped", out)

    def test_strict_fails_on_tsc_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_tsc",
                """
import unittest
class T(unittest.TestCase):
    def test_s(self): self.skipTest("tsc not found")
""",
            )
            code, _out, err = self._run_with_dir(d, ["--strict"])
            self.assertEqual(code, 1)
            self.assertIn("tsc not found", err)

    def test_strict_fails_on_pi_node_modules_skip_via_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_pi",
                """
import unittest
class T(unittest.TestCase):
    def test_s(self): self.skipTest("the Pi install's node_modules not found")
""",
            )
            code, _out, err = self._run_with_dir(d, [], env_override={"H2_STRICT_TESTS": "1"})
            self.assertEqual(code, 1)
            self.assertIn("node_modules", err)

    def test_strict_sets_h2_require_tsc_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_env",
                """
import os, unittest
class T(unittest.TestCase):
    def test_env(self):
        self.assertEqual(os.environ.get("H2_REQUIRE_TSC"), "1")
        self.assertEqual(os.environ.get("H2_STRICT_TESTS"), "1")
""",
            )
            code, _out, err = self._run_with_dir(d, ["--strict"])
            self.assertEqual(code, 0, err)

    def test_failing_module_exits_1_and_prints_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_fail",
                """
import unittest
class T(unittest.TestCase):
    def test_bad(self):
        self.fail("boom-marker")
""",
            )
            code, out, err = self._run_with_dir(d, [])
            self.assertEqual(code, 1)
            self.assertRegex(out, r"FAIL\s+test_fail")
            self.assertIn("1 module(s) FAILED", out)
            self.assertIn("boom-marker", err)

    def test_import_error_exits_1_and_prints_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(d, "test_bad_import", "import definitely_missing_module_xyz_123\n")
            code, out, err = self._run_with_dir(d, [])
            self.assertEqual(code, 1)
            self.assertRegex(out, r"FAIL\s+test_bad_import")
            self.assertIn("definitely_missing_module_xyz_123", err)

    def test_sys_exit_0_at_import_is_failure_with_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_exit_zero",
                """
import sys
print("exiting early at import", file=sys.stderr)
sys.exit(0)
""",
            )
            code, out, err = self._run_with_dir(d, [])
            self.assertEqual(code, 1)
            self.assertNotRegex(out, r"ok\s+test_exit_zero")
            self.assertRegex(out, r"FAIL\s+test_exit_zero")
            self.assertIn("exiting early at import", err)

    def test_zero_tests_zero_skips_is_failure_with_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_empty",
                """
import sys
print("empty module output", file=sys.stderr)
""",
            )
            code, out, err = self._run_with_dir(d, [])
            self.assertEqual(code, 1)
            self.assertNotRegex(out, r"ok\s+test_empty")
            self.assertRegex(out, r"FAIL\s+test_empty")
            self.assertIn("empty module output", err)

    def test_stderr_before_skip_captures_skip_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_stderr_skip",
                """
import sys, unittest
class T(unittest.TestCase):
    def test_s(self):
        sys.stderr.write("noisy warning without newline")
        self.skipTest("tsc not found")
""",
            )
            code, out, err = self._run_with_dir(d, ["--strict"])
            self.assertEqual(code, 1)
            self.assertIn("1x tsc not found", out)
            self.assertIn("tsc not found", err)

    def test_non_strict_allows_tsc_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_tsc",
                """
import unittest
class T(unittest.TestCase):
    def test_s(self): self.skipTest("tsc not found")
""",
            )
            code, out, err = self._run_with_dir(d, [])
            self.assertEqual(code, 0, err)
            self.assertIn("1 skipped", out)
            self.assertIn("1x tsc not found", out)

    def test_strict_only_failure_reports_strict_violation_not_zero_failed_and_not_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_tsc",
                """
import unittest
class T(unittest.TestCase):
    def test_s(self): self.skipTest("tsc not found")
""",
            )
            code, out, err = self._run_with_dir(d, ["--strict"])
            self.assertEqual(code, 1)
            self.assertNotIn("0 module(s) FAILED", out)
            self.assertNotRegex(out, r"ok\s+test_tsc")
            self.assertIn("strict", out.lower())
            self.assertIn("tsc not found", err)

    def test_strict_fails_on_node_not_installed_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(
                d,
                "test_node",
                """
import unittest
class T(unittest.TestCase):
    def test_s(self): self.skipTest("node not installed")
""",
            )
            code, out, err = self._run_with_dir(d, ["--strict"])
            self.assertEqual(code, 1)
            self.assertNotRegex(out, r"ok\s+test_node")
            self.assertIn("node not installed", err)


if __name__ == "__main__":
    unittest.main()
