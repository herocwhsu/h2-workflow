#!/usr/bin/env python3
"""TDD tests for h2-workflow global hooks (global-hook.sh, sh-check.sh, secret-scan.sh)."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
GLOBAL_HOOK = REPO_ROOT / "hooks" / "global-hook.sh"
SECRET_SCAN = REPO_ROOT / "hooks" / "secret-scan.sh"


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def _init_repo_ahead_of_origin(tmp: pathlib.Path) -> pathlib.Path:
    origin = tmp / "origin.git"
    work = tmp / "repo"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    env = _git_env()
    (work / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], check=True, env=env)
    subprocess.run(["git", "-C", str(work), "push", "-q", "-u", "origin", "HEAD"], check=True)

    # Local commit ahead of origin/main; working tree remains clean.
    (work / "app.py").write_text("print('v2')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "ahead"], check=True, env=env)
    return work


class TestGlobalHooks(unittest.TestCase):
    def test_edit_non_sh_fast_skips_for_claude_and_agy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            py_file = pathlib.Path(td) / "demo.py"
            py_file.write_text("x = 1\n", encoding="utf-8")

            claude_in = json.dumps({"tool_input": {"file_path": str(py_file)}, "cwd": td})
            r1 = subprocess.run(["bash", str(GLOBAL_HOOK), "claude", "edit"], input=claude_in, text=True, capture_output=True)
            self.assertEqual(r1.returncode, 0)
            self.assertEqual(r1.stdout.strip(), "")

            agy_in = json.dumps({"toolCall": {"args": {"TargetFile": str(py_file)}}, "workspacePaths": [td]})
            r2 = subprocess.run(["bash", str(GLOBAL_HOOK), "agy", "edit"], input=agy_in, text=True, capture_output=True)
            self.assertEqual(r2.returncode, 0)
            self.assertEqual(r2.stdout.strip(), "{}")

    def test_edit_broken_sh_still_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sh_file = pathlib.Path(td) / "broken.sh"
            sh_file.write_text("#!/usr/bin/env bash\nif true; then\n", encoding="utf-8")
            payload = json.dumps({"tool_input": {"file_path": str(sh_file)}, "cwd": td})
            res = subprocess.run(["bash", str(GLOBAL_HOOK), "claude", "edit"], input=payload, text=True, capture_output=True)
            self.assertEqual(res.returncode, 2)
            self.assertIn("syntax error", res.stderr.lower())

    def test_stop_ahead_of_upstream_clean_worktree_skips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _init_repo_ahead_of_origin(pathlib.Path(td))
            res = subprocess.run(["bash", str(SECRET_SCAN)], cwd=work, text=True, capture_output=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("SKIP", res.stdout)
            self.assertNotIn("Gitleaks secret scan", res.stdout)

    def test_stop_dirty_file_skips_osv_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _init_repo_ahead_of_origin(pathlib.Path(td))
            (work / "package-lock.json").write_text('{"name":"x","lockfileVersion":3}\n', encoding="utf-8")
            res = subprocess.run(["bash", str(SECRET_SCAN)], cwd=work, text=True, capture_output=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("Gitleaks secret scan", res.stdout)
            self.assertNotIn("OSV dependency scan", res.stdout)

    @unittest.skipUnless(shutil.which("gitleaks"), "gitleaks not installed")
    def test_stop_dirty_file_with_secret_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _init_repo_ahead_of_origin(pathlib.Path(td))
            # Construct a gitleaks-detectable fake GitHub PAT at runtime so this test file stays clean.
            fake_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
            (work / "leak.txt").write_text(f"TOKEN={fake_pat}\n", encoding="utf-8")
            res = subprocess.run(["bash", str(SECRET_SCAN)], cwd=work, text=True, capture_output=True)
            self.assertEqual(res.returncode, 2)
            self.assertIn("gitleaks found potential secrets", res.stderr.lower())


if __name__ == "__main__":
    unittest.main()
