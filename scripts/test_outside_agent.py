#!/usr/bin/env python3
"""Unit tests for outside_agent.py timeout policy."""

import importlib.util
import pathlib
import unittest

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


if __name__ == "__main__":
    unittest.main()
