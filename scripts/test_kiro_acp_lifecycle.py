#!/usr/bin/env python3
"""Lifecycle guards for scripts/kiro-acp/kiro-acp.sh, run in a temp sandbox with no network."""

import os
import pathlib
import subprocess
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).with_name("kiro-acp") / "kiro-acp.sh"


def run(args, env_extra):
    env = {**os.environ, **env_extra}
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=30)


class TestKiroAcpLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.agent = self.root / "agent"
        self.agent.mkdir()
        self.env = {
            "PI_CODING_AGENT_DIR": str(self.agent),
            "KIRO_ACP_ENV_FILE": str(self.root / "env.kiro-acp"),
            "KIRO_ACP_PORT": "47989",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_uninstall_removes_managed_dir_env_pid_and_log(self):
        repo = self.agent / "kiro-acp"
        repo.mkdir()
        for f in (self.root / "env.kiro-acp", self.agent / "kiro-acp.log"):
            f.write_text("x")
        r = run(["uninstall"], {**self.env, "KIRO_ACP_REPO_DIR": str(repo)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(repo.exists())
        self.assertFalse((self.root / "env.kiro-acp").exists())
        self.assertFalse((self.agent / "kiro-acp.log").exists())

    def test_uninstall_refuses_repo_dir_outside_managed_dir(self):
        outside = self.root / "precious"
        (outside / ".git").mkdir(parents=True)
        r = run(["uninstall"], {**self.env, "KIRO_ACP_REPO_DIR": str(outside)})
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(outside.exists())

    def test_stale_pid_of_unrelated_process_is_not_treated_as_running(self):
        sleeper = subprocess.Popen(["sleep", "30"])
        try:
            (self.agent / "kiro-acp.pid").write_text(str(sleeper.pid))
            r = run(["status"], {**self.env, "KIRO_ACP_REPO_DIR": str(self.agent / "kiro-acp")})
            self.assertIn("stopped", r.stdout)
            r = run(["stop"], {**self.env, "KIRO_ACP_REPO_DIR": str(self.agent / "kiro-acp")})
            self.assertIsNone(sleeper.poll(), "stop must not kill an unrelated process")
        finally:
            sleeper.kill()
            sleeper.wait()

    def test_update_without_install_fails_without_touching_state(self):
        r = run(["update"], {**self.env, "KIRO_ACP_REPO_DIR": str(self.agent / "kiro-acp")})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not installed", r.stderr)


if __name__ == "__main__":
    unittest.main()
