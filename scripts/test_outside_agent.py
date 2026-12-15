#!/usr/bin/env python3
"""Unit tests for outside_agent.py timeout policy."""

import importlib.util
import pathlib
import unittest
from datetime import datetime, timezone

SCRIPT_PATH = pathlib.Path(__file__).with_name("outside_agent.py")


def load_module():
    spec = importlib.util.spec_from_file_location("outside_agent", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestOutsideAgentTimeout(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_default_timeout_is_at_least_1200_for_all_purposes(self):
        for purpose in ("delegate", "review", "investigate"):
            self.assertGreaterEqual(self.mod.default_timeout(purpose), 1200)
            self.assertEqual(self.mod.resolve_timeout(None, purpose), 1200)

    def test_resolve_timeout_clamps_values_below_1200_and_preserves_higher(self):
        for purpose in ("delegate", "review", "investigate"):
            self.assertEqual(self.mod.resolve_timeout(1, purpose), 1200)
            self.assertEqual(self.mod.resolve_timeout(110, purpose), 1200)
            self.assertEqual(self.mod.resolve_timeout(1199, purpose), 1200)
            self.assertEqual(self.mod.resolve_timeout(1200, purpose), 1200)
            self.assertEqual(self.mod.resolve_timeout(1800, purpose), 1800)

    def test_order_candidates_rotates_lru_and_demotes_caller_for_investigate(self):
        conf = ["claude-kiro", "codex-kiro", "agy"]
        now = datetime(2026, 12, 15, 5, 0, 0, tzinfo=timezone.utc)

        # Fresh state: caller=gemini -> non-caller claude-kiro, codex-kiro first; agy last
        order1, _ = self.mod.order_candidates(conf, {}, now, "investigate", "gemini")
        self.assertEqual(order1, ["claude-kiro", "codex-kiro", "agy"])

        # After claude-kiro was used most recently, codex-kiro should be preferred next
        state = {"last_used": {"claude-kiro": "2026-12-15T04:55:00+00:00"}}
        order2, _ = self.mod.order_candidates(conf, state, now, "review", "gemini")
        self.assertEqual(order2, ["codex-kiro", "claude-kiro", "agy"])

        # After codex-kiro is used more recently than claude-kiro, claude-kiro rotates back to front
        state["last_used"]["codex-kiro"] = "2026-12-15T04:59:00+00:00"
        order3, _ = self.mod.order_candidates(conf, state, now, "investigate", "gemini")
        self.assertEqual(order3, ["claude-kiro", "codex-kiro", "agy"])

        # Caller=claude during investigate still puts claude-kiro last even if unused
        order4, _ = self.mod.order_candidates(conf, {}, now, "investigate", "claude")
        self.assertEqual(order4[-1], "claude-kiro")

        # Malformed last_used (non-dict) must not crash
        for bad in (None, [], "bad"):
            order5, _ = self.mod.order_candidates(conf, {"last_used": bad}, now, "review", "gemini")
            self.assertEqual(order5, ["claude-kiro", "codex-kiro", "agy"])

    def test_acp_agents_build_read_only_argv_and_refuse_edits(self):
        self.mod.load_models()
        c_argv = self.mod.build_argv("claude-kiro-acp", "review diff", "review", allow_edits=False)
        self.assertEqual(c_argv[0], "claude")
        self.assertIn("plan", c_argv)

        x_argv = self.mod.build_argv("codex-kiro-acp", "review diff", "review", allow_edits=False)
        self.assertEqual(x_argv[0], "codex")
        self.assertIn("read-only", x_argv)
        self.assertTrue(any("7789/v1" in a for a in x_argv))

        for name in ("claude-kiro-acp", "codex-kiro-acp"):
            with self.assertRaises(ValueError):
                self.mod.build_argv(name, "edit", "delegate", allow_edits=True)


if __name__ == "__main__":
    unittest.main()
