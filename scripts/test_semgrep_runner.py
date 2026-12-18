#!/usr/bin/env python3
"""Tests for hooks/semgrep-runner.sh stack isolation and repo-local overrides."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
RUNNER = REPO_ROOT / "hooks" / "semgrep-runner.sh"


def _init_git(repo: pathlib.Path) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=env)


class TestSemgrepRunner(unittest.TestCase):
    def test_python_repo_loads_only_python_template_and_filters_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            _init_git(repo)
            (repo / ".semgrep.local.yml").write_text("rules: []\n", encoding="utf-8")
            (repo / "agent-harness.json").write_text(
                json.dumps({
                    "stack": ["python"],
                    "semgrep": {
                        "extends": ["python"],
                        "exclude": ["tests/fixtures/**"],
                        "extraConfig": ".semgrep.local.yml",
                        "args": ["--severity", "ERROR"],
                    },
                }),
                encoding="utf-8",
            )
            (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
            (repo / "other.go").write_text("package main\n", encoding="utf-8")
            (repo / "notes.md").write_text("hi\n", encoding="utf-8")

            res = subprocess.run(["bash", str(RUNNER), "--dry-run", str(repo)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertEqual(out["targets"], ["app.py"])
            self.assertTrue(any(c.endswith("templates/semgrep/python.yml") for c in out["configs"]))
            self.assertTrue(any(c.endswith(".semgrep.local.yml") for c in out["configs"]))
            self.assertFalse(any("go.yml" in c for c in out["configs"]))
            self.assertIn("--exclude", out["cmd"])
            self.assertIn("tests/fixtures/**", out["cmd"])
            self.assertIn("--severity", out["cmd"])

    def test_skips_when_no_matching_stack_files_changed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            _init_git(repo)
            (repo / "agent-harness.json").write_text(
                json.dumps({"stack": ["go"], "semgrep": {"extends": ["go"]}}),
                encoding="utf-8",
            )
            (repo / "notes.md").write_text("only docs changed\n", encoding="utf-8")
            res = subprocess.run(["bash", str(RUNNER), "--dry-run", str(repo)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("SKIP", res.stdout)

    def test_skips_when_semgrep_disabled_or_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            _init_git(repo)
            (repo / "agent-harness.json").write_text(
                json.dumps({"stack": ["python"], "semgrep": {"enabled": False}}),
                encoding="utf-8",
            )
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            res = subprocess.run(["bash", str(RUNNER), "--dry-run", str(repo)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("SKIP", res.stdout)

    def test_unknown_template_fails_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            _init_git(repo)
            (repo / "agent-harness.json").write_text(
                json.dumps({"stack": ["python"], "semgrep": {"extends": ["nonexistent"]}}),
                encoding="utf-8",
            )
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            res = subprocess.run(["bash", str(RUNNER), "--dry-run", str(repo)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 2)
            self.assertIn("unknown template", res.stderr)


if __name__ == "__main__":
    unittest.main()
