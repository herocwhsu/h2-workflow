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
            for k in ("H2_STRICT_TESTS", "H2_REQUIRE_TSC", "H2_REQUIRE_PI", "H2_TEST_WORKERS", "H2_TEST_NICE", "CI"):
                os.environ.pop(k, None)
            os.environ["PI_CODING_AGENT_DIR"] = str(tmpdir / ".agent")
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

    def test_resolve_workers_and_nice_precedence(self) -> None:
        runner = _load_runner()
        # Local defaults: reserve 2 cores on 6-core host, clamp min 2, nice 10
        w, src, warns = runner.resolve_workers(20, env={}, host_config={}, cpu_count=6)
        self.assertEqual((w, src, warns), (4, "default", []))
        w2, _, _ = runner.resolve_workers(20, env={}, host_config={}, cpu_count=2)
        self.assertEqual(w2, 2)
        n, nwarns = runner.resolve_nice(env={}, host_config={})
        self.assertEqual((n, nwarns), (10, []))

        # CI defaults: full cpu_count (including 1-CPU hosts) and nice 0
        w_ci, src_ci, _ = runner.resolve_workers(20, env={"CI": "true"}, host_config={}, cpu_count=6)
        self.assertEqual((w_ci, src_ci), (6, "ci"))
        w_ci1, _, _ = runner.resolve_workers(20, env={"CI": "true"}, host_config={}, cpu_count=1)
        self.assertEqual(w_ci1, 1)
        n_ci, _ = runner.resolve_nice(env={"CI": "true"}, host_config={})
        self.assertEqual(n_ci, 0)

        # host-local.json overrides defaults per host
        cfg = {"tests": {"maxWorkers": 3, "nice": 12}}
        w_hl, src_hl, warns_hl = runner.resolve_workers(20, env={}, host_config=cfg, cpu_count=6)
        self.assertEqual((w_hl, src_hl, warns_hl), (3, "host-local.json", []))
        n_hl, nwarns_hl = runner.resolve_nice(env={}, host_config=cfg)
        self.assertEqual((n_hl, nwarns_hl), (12, []))

        # Env vars override host-local.json, and workers are clamped to module count
        w_env, src_env, _ = runner.resolve_workers(2, env={"H2_TEST_WORKERS": "5"}, host_config=cfg, cpu_count=6)
        self.assertEqual((w_env, src_env), (2, "env"))
        w_seq, src_seq, _ = runner.resolve_workers(10, env={"H2_TEST_WORKERS": "1"}, host_config=cfg, cpu_count=6)
        self.assertEqual((w_seq, src_seq), (1, "env"))
        n_env, _ = runner.resolve_nice(env={"H2_TEST_NICE": "0"}, host_config=cfg)
        self.assertEqual(n_env, 0)

        # Malformed host-local.json values warn and fall back cleanly (bool and null included)
        bad_cfg = {"tests": {"maxWorkers": True, "nice": 99}}
        w_bad, src_bad, warns_bad = runner.resolve_workers(10, env={}, host_config=bad_cfg, cpu_count=6)
        self.assertEqual((w_bad, src_bad), (4, "default"))
        self.assertTrue(warns_bad)
        n_bad, nwarns_bad = runner.resolve_nice(env={}, host_config=bad_cfg)
        self.assertEqual(n_bad, 10)
        self.assertTrue(nwarns_bad)
        _, _, warns_null = runner.resolve_workers(10, env={}, host_config={"tests": None}, cpu_count=6)
        self.assertTrue(warns_null)

    def test_invalid_env_overrides_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            self._write_module(d, "test_ok", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n")
            for bad_env in (
                {"H2_TEST_WORKERS": "0"},
                {"H2_TEST_WORKERS": "-2"},
                {"H2_TEST_WORKERS": " "},
                {"H2_TEST_WORKERS": "abc"},
                {"H2_TEST_NICE": "-1"},
                {"H2_TEST_NICE": "20"},
                {"H2_TEST_NICE": " "},
                {"H2_TEST_NICE": "nope"},
            ):
                code, _out, err = self._run_with_dir(d, [], env_override=bad_env)
                self.assertEqual(code, 2, f"expected exit 2 for {bad_env}, got {code}, err={err}")

    def test_host_local_config_applied_and_child_process_inherits_nice_without_mutating_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            agent = d / ".agent"
            agent.mkdir()
            (agent / "host-local.json").write_text('{"tests": {"maxWorkers": 3, "nice": 11}}\n', encoding="utf-8")
            self._write_module(
                d,
                "test_nice_check",
                """
import os, unittest
class T(unittest.TestCase):
    def test_nice(self):
        if hasattr(os, "nice"):
            self.assertGreaterEqual(os.nice(0), 11)
""",
            )
            parent_before = os.nice(0) if hasattr(os, "nice") else 0
            code, out, err = self._run_with_dir(d, [])
            parent_after = os.nice(0) if hasattr(os, "nice") else 0
            self.assertEqual(code, 0, err)
            self.assertEqual(parent_after, parent_before, "parent process nice must not be mutated")
            self.assertIn("workers=1", out)
            self.assertIn("nice=11", out)
            self.assertIn("source=host-local.json", out)


if __name__ == "__main__":
    unittest.main()
