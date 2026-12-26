#!/usr/bin/env python3
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import agentfs  # noqa: E402


class TestAgentDir(unittest.TestCase):
    def test_override_expands_tilde(self) -> None:
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home, "PI_CODING_AGENT_DIR": "~/custom"}):
            self.assertEqual(agentfs.agent_dir(), pathlib.Path(home) / "custom")

    def test_env_wins_and_empty_counts_as_unset(self) -> None:
        home = pathlib.Path("/h")
        with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": "/custom"}):
            self.assertEqual(agentfs.agent_dir(home), pathlib.Path("/custom"))
        with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": ""}):
            self.assertEqual(agentfs.agent_dir(home), pathlib.Path("/h/.pi/agent"))


class TestAtomicWrite(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.td.name)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_new_file_is_private_unless_a_mode_is_given(self) -> None:
        p = self.dir / "sub" / "a.json"
        agentfs.atomic_write_text(p, "x")
        self.assertEqual(p.read_text(), "x")
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        q = self.dir / "b.json"
        agentfs.atomic_write_text(q, "y", mode=0o644)
        self.assertEqual(q.stat().st_mode & 0o777, 0o644)

    def test_existing_mode_is_kept(self) -> None:
        p = self.dir / "c.json"
        p.write_text("old")
        p.chmod(0o640)
        agentfs.atomic_write_text(p, "new")
        self.assertEqual((p.read_text(), p.stat().st_mode & 0o777), ("new", 0o640))

    def test_failed_write_leaves_the_old_file_and_no_temp(self) -> None:
        p = self.dir / "d.json"
        p.write_text("old")
        with mock.patch.object(agentfs.os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                agentfs.atomic_write_text(p, "new")
        self.assertEqual(p.read_text(), "old")
        self.assertEqual(sorted(x.name for x in self.dir.iterdir()), ["d.json"])


if __name__ == "__main__":
    unittest.main()
