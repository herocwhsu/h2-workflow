#!/usr/bin/env python3
"""Every writer and reader of a stored credential must agree on the lookup attributes."""

import pathlib
import re
import subprocess
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent


def tracked_text_files():
    out = subprocess.check_output(["git", "ls-files"], cwd=REPO, text=True).splitlines()
    for rel in out:
        if rel.endswith((".sh", ".py", ".ts")) and not pathlib.Path(rel).name.startswith("test_"):
            yield rel, (REPO / rel).read_text(encoding="utf-8", errors="replace")


class TestSecretToolAttributes(unittest.TestCase):
    def test_secret_tool_lookups_use_the_username_attribute_the_writers_store(self):
        bad = []
        for rel, text in tracked_text_files():
            for n, line in enumerate(text.splitlines(), 1):
                if "secret-tool lookup" in line and re.search(r"\baccount\b", line):
                    bad.append(f"{rel}:{n}")
        self.assertEqual(bad, [], "secret-tool entries are stored with `username`, a lookup by `account` finds nothing")


if __name__ == "__main__":
    unittest.main()
