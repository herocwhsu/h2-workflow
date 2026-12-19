#!/usr/bin/env python3
"""Run the dependency-free TypeScript unit tests (extensions/**/*.test.ts) with node --test."""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
EXTENSIONS = REPO_ROOT / "extensions"


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestTsUnits(unittest.TestCase):
    def test_extension_units(self) -> None:
        files = sorted(str(p) for p in EXTENSIONS.rglob("*.test.ts"))
        self.assertTrue(files, "no extensions/**/*.test.ts found")
        res = subprocess.run(["node", "--test", *files], text=True, capture_output=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout[-4000:] + res.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
