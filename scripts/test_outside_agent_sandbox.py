#!/usr/bin/env python3
"""OS sandbox for review --allow-exec / investigate: the repo is write-protected, scratch space is not."""

import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT_PATH = pathlib.Path(__file__).with_name("outside_agent.py")


def load_module():
    spec = importlib.util.spec_from_file_location("outside_agent", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["outside_agent"] = mod
    spec.loader.exec_module(mod)
    return mod


def make_repo(base: pathlib.Path) -> pathlib.Path:
    repo = base / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".gitignore").write_text("target/\n__pycache__/\n.env\n")
    (repo / "m.py").write_text("print(1)\n")
    (repo / ".env").write_text("SECRET=1\n")
    (repo / "target").mkdir()
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "init"], check=True)
    return repo


class TestProfile(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(os.path.realpath(self.tmp.name))
        self.repo = make_repo(self.base)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ignored_dirs_are_writable_but_env_files_and_git_are_not(self):
        dirs = self.mod._writable_ignored_dirs(self.repo)
        self.assertIn("target", dirs)
        self.assertFalse(any(d.startswith(".env") or d.startswith(".git") for d in dirs), dirs)
        profile = self.mod.sandbox_profile(self.repo)
        self.assertIn(f'(deny file-write* (subpath "{self.repo}"))', profile)
        self.assertNotIn(".env", profile.split("(deny", 1)[1].split("(allow file-write*", 1)[-1])

    def test_profile_quotes_awkward_paths(self):
        q = self.mod._sbpl_quote('/a "b"\\c')
        self.assertEqual(q, '"/a \\"b\\"\\\\c"')

    def test_refuses_a_root_that_contains_home(self):
        with self.assertRaises(ValueError):
            self.mod.sandbox_wrap(["true"], pathlib.Path.home())
        with self.assertRaises(ValueError):
            self.mod.sandbox_wrap(["true"], pathlib.Path("/"))


@unittest.skipUnless(sys.platform == "darwin", "sandbox-exec is macOS only")
class TestSandboxEnforced(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.tmp = tempfile.TemporaryDirectory(dir=str(pathlib.Path.home()))
        self.base = pathlib.Path(os.path.realpath(self.tmp.name))
        self.repo = make_repo(self.base)
        self.scratch = self.base / "scratch"
        self.scratch.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def sh(self, cmd):
        argv = self.mod.sandbox_wrap(["sh", "-c", cmd], self.repo)
        return subprocess.run(argv, cwd=self.repo, capture_output=True, text=True, timeout=30).returncode

    def test_repo_sources_git_and_env_are_protected_scratch_and_build_dirs_are_not(self):
        self.assertNotEqual(self.sh("echo x >> m.py"), 0)
        self.assertNotEqual(self.sh("echo x > new.txt"), 0)
        self.assertNotEqual(self.sh("echo x > .gitignore"), 0)
        self.assertNotEqual(self.sh("echo x > .env"), 0)
        self.assertNotEqual(self.sh("git -c user.email=a@b -c user.name=t commit --allow-empty -qm x"), 0)
        self.assertEqual(self.sh("echo x > target/out.o"), 0)
        self.assertEqual(self.sh(f"echo x > {self.scratch}/ok.txt"), 0)
        self.assertEqual(self.sh("git status --short && git log --oneline -n1 && python3 -c 'import m'"), 0)
        self.assertEqual((self.repo / "m.py").read_text(), "print(1)\n")
        self.assertEqual(self.mod._status_snapshot(str(self.repo)), "")

    def test_run_one_discards_a_result_when_the_workspace_changed(self):
        mod = self.mod
        mod.sandbox_available = lambda: True
        mod.sandbox_wrap = lambda argv, root: argv
        mod.build_argv = lambda *a, **k: ["sh", "-c", f"echo done; echo x > {self.repo}/leak.txt"]
        cls, out = mod.run_one("kiro-cli:claude", "p", "investigate", False, 30, str(self.repo))
        self.assertEqual(cls, "error")
        self.assertIn("changed during investigate", out)

    def test_review_allow_exec_is_refused_without_a_sandbox(self):
        mod = self.mod
        mod.sandbox_available = lambda: False
        cls, out = mod.run_one("kiro-cli:claude", "p", "review", False, 30, str(self.repo), None, None, True)
        self.assertEqual(cls, "error")
        self.assertIn("sandbox-exec", out)
        self.assertIsNotNone(mod.precheck("kiro-cli:claude", {}, purpose="review", allow_exec=True))


class TestExecArgv(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.mod.load_models()

    def flat(self, name, purpose, allow_exec):
        return " ".join(self.mod.build_argv(name, "p", purpose, False, allow_exec=allow_exec))

    def test_review_gains_exec_tools_only_with_allow_exec(self):
        self.assertNotIn("execute_bash", self.flat("kiro-cli:claude", "review", False))
        self.assertIn("execute_bash", self.flat("kiro-cli:claude", "review", True))
        self.assertNotIn("danger-full-access", self.flat("kiro-gw:gpt", "review", False))
        self.assertIn("danger-full-access", self.flat("kiro-gw:gpt", "review", True))
        self.assertNotIn("Bash,Read", self.flat("kiro-gw:claude", "review", False))
        self.assertIn("Bash,Read", self.flat("kiro-gw:claude", "review", True))
        self.assertIn("--permission-mode default", self.flat("kiro-gw:claude", "review", True))
        self.assertIn("regex:^.*$", self.flat("agy:gemini", "review", True))
        self.assertNotIn("regex:^.*$", self.flat("agy:gemini", "review", False))

    def test_acp_refuses_allow_exec(self):
        why = self.mod.precheck("kiro-acp:claude", {}, purpose="review", allow_exec=True)
        self.assertIn("cannot run commands", why)

    def test_allow_exec_has_no_effect_on_non_review_write_flags(self):
        for name in ("kiro-gw:claude", "kiro-cli:gpt", "agy:gemini"):
            text = self.flat(name, "review", True)
            self.assertNotIn("--dangerously-skip-permissions", text)
            self.assertNotIn("fs_write", text)


if __name__ == "__main__":
    unittest.main()
