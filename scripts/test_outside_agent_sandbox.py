#!/usr/bin/env python3
"""OS sandbox for review --allow-exec / investigate: the repo is write-protected, scratch space is not."""

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import outside_agent_sandbox as oa_sandbox  # noqa: E402
from outside_agents import argv as oa_argv  # noqa: E402
from outside_agents import catalog as oa_catalog  # noqa: E402
from outside_agents import runner as oa_runner  # noqa: E402

SCRIPT_PATH = pathlib.Path(__file__).with_name("outside_agent.py")


class PatchMixin:
    def _patch(self, target, name, value):
        p = unittest.mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)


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
        self.tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(os.path.realpath(self.tmp.name))
        self.repo = make_repo(self.base)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ignored_dirs_are_writable_but_env_files_and_git_are_not(self):
        dirs = oa_sandbox._writable_ignored_dirs(self.repo)
        self.assertIn("target", dirs)
        self.assertFalse(any(d.startswith(".env") or d.startswith(".git") for d in dirs), dirs)
        profile = oa_sandbox.sandbox_profile(self.repo)
        self.assertIn(f'(deny file-write* (subpath "{self.repo}"))', profile)
        allows = [r for r in profile.split("(") if r.startswith("allow file-write*")]
        self.assertTrue(allows)
        self.assertFalse(any(".env" in r or "/.git" in r for r in allows), allows)
        self.assertLess(profile.index("(allow file-write*"), profile.rindex("(deny file-write* (regex"))

    def test_profile_quotes_awkward_paths(self):
        q = oa_sandbox._sbpl_quote('/a "b"\\c')
        self.assertEqual(q, '"/a \\"b\\"\\\\c"')

    def test_refuses_a_root_that_contains_home(self):
        with self.assertRaises(ValueError):
            oa_sandbox.sandbox_wrap(["true"], pathlib.Path.home())
        with self.assertRaises(ValueError):
            oa_sandbox.sandbox_wrap(["true"], pathlib.Path("/"))


@unittest.skipUnless(sys.platform == "darwin", "sandbox-exec is macOS only")
class TestSandboxEnforced(PatchMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=str(pathlib.Path.home()))
        self.base = pathlib.Path(os.path.realpath(self.tmp.name))
        self.repo = make_repo(self.base)
        self.scratch = self.base / "scratch"
        self.scratch.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def sh(self, cmd):
        argv = oa_sandbox.sandbox_wrap(["sh", "-c", cmd], self.repo)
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
        self.assertEqual(oa_sandbox._status_snapshot(str(self.repo)).strip(), "")

    def test_pi_config_bin_symlinks_and_ancestors_are_write_protected(self):
        pi_root = self.base / "pi-home"
        agent_dir = pi_root / "agent"
        state_dir = agent_dir / "state"
        bin_dir = agent_dir / "bin"
        ext_dir = self.base / "dotfiles"
        out_dir = self.base / "custom-oa"
        for d in (state_dir, bin_dir, ext_dir, out_dir):
            d.mkdir(parents=True)
        real_cfg = ext_dir / "host-local.json"
        real_cfg.write_text('{"outsideAgents": ["direct:claude"]}\n', encoding="utf-8")
        link_cfg = agent_dir / "host-local.json"
        link_cfg.symlink_to(real_cfg)
        lock_cfg = agent_dir / "host-local.json.lock"
        missing_conf = agent_dir / "outside-agents.conf"
        override_conf = out_dir / "outside-agents.conf"
        override_conf.write_text("direct:claude\n", encoding="utf-8")
        bin_cmd = bin_dir / "agent-cred"
        bin_cmd.write_text("#!/bin/sh\n", encoding="utf-8")

        with unittest.mock.patch.dict(
            os.environ,
            {"PI_CODING_AGENT_DIR": str(agent_dir), "OUTSIDE_AGENT_DIR": str(out_dir)},
        ):
            # Direct write, target write, symlink replace, lock write, missing creation, bin write, ancestor renames all blocked.
            self.assertNotEqual(self.sh(f'echo bad > "{link_cfg}"'), 0)
            self.assertNotEqual(self.sh(f'echo bad > "{real_cfg}"'), 0)
            self.assertNotEqual(self.sh(f'rm "{link_cfg}" && echo bad > "{link_cfg}"'), 0)
            self.assertNotEqual(self.sh(f'echo bad > "{state_dir}/tmp" && mv "{state_dir}/tmp" "{link_cfg}"'), 0)
            self.assertNotEqual(self.sh(f'echo bad > "{lock_cfg}"'), 0)
            self.assertNotEqual(self.sh(f'echo bad > "{missing_conf}"'), 0)
            self.assertNotEqual(self.sh(f'ln -s /tmp/x "{missing_conf}"'), 0)
            self.assertNotEqual(self.sh(f'echo bad > "{override_conf}"'), 0)
            self.assertNotEqual(self.sh(f'echo bad > "{bin_cmd}"'), 0)
            self.assertNotEqual(self.sh(f'echo bad > "{bin_dir}/new-tool"'), 0)
            self.assertNotEqual(self.sh(f'mv "{agent_dir}" "{pi_root}/agent.bak"'), 0)
            self.assertNotEqual(self.sh(f'mv "{ext_dir}" "{self.base}/dotfiles.bak"'), 0)
            # Legitimate state writes inside agent/state and scratch still succeed.
            self.assertEqual(self.sh(f'echo ok > "{state_dir}/ok.json"'), 0)
            self.assertEqual(self.sh(f'echo ok > "{self.scratch}/ok2.txt"'), 0)

    def test_multihop_file_and_dir_symlinks_and_missing_ancestors_cannot_be_planted(self):
        sync_dot = self.base / "sync" / "dotfiles"
        (sync_dot / "other-app").mkdir(parents=True)
        real_hl = sync_dot / "host-local.json"
        real_hl.write_text('{"outsideAgents": ["direct:claude"]}\n', encoding="utf-8")
        dot_link = self.base / "dotfiles"
        dot_link.symlink_to(sync_dot)
        agent_dir = self.base / "agent-mh"
        mid_dir = self.base / "mid"
        evil_dir = self.base / "evil-oa"
        agent_dir.mkdir()
        mid_dir.mkdir()
        evil_dir.mkdir()
        (evil_dir / "outside-agents.conf").write_text("direct:gpt\n", encoding="utf-8")
        mid_link = mid_dir / "m.json"
        mid_link.symlink_to(dot_link / "host-local.json")
        hl_link = agent_dir / "host-local.json"
        hl_link.symlink_to(mid_link)
        missing_oa = self.base / "missing-parent" / "oa"

        with unittest.mock.patch.dict(
            os.environ,
            {"PI_CODING_AGENT_DIR": str(agent_dir), "OUTSIDE_AGENT_DIR": str(missing_oa)},
        ):
            # Multi-hop file & dir symlinks cannot be unlinked, moved, or overwritten.
            self.assertNotEqual(self.sh(f'rm "{mid_link}"'), 0)
            self.assertNotEqual(self.sh(f'echo bad > "{mid_link}"'), 0)
            self.assertNotEqual(self.sh(f'rm "{dot_link}"'), 0)
            self.assertNotEqual(self.sh(f'mv "{dot_link}" "{self.base}/dot.bak"'), 0)
            self.assertNotEqual(self.sh(f'echo bad > "{dot_link}/host-local.json"'), 0)
            # Sibling writable subdir under the symlinked dir remains writable.
            self.assertEqual(self.sh(f'echo ok > "{dot_link}/other-app/ok.txt"'), 0)
            # Missing ancestor cannot be planted via symlink or mv to bypass the protected leaf.
            self.assertNotEqual(self.sh(f'ln -s "{evil_dir}" "{missing_oa.parent}"'), 0)
            self.assertNotEqual(self.sh(f'mv "{evil_dir}" "{missing_oa.parent}"'), 0)
            self.assertNotEqual(self.sh(f'mkdir -p "{missing_oa}"'), 0)

    def test_run_one_discards_a_result_when_the_workspace_changed(self):
        self._patch(oa_runner, "sandbox_available", lambda: True)
        self._patch(oa_runner, "sandbox_wrap", lambda argv, root, chain=None: argv)
        self._patch(oa_runner, "build_argv", lambda *a, **k: ["sh", "-c", f"echo done; echo x > {self.repo}/leak.txt"])
        cls, out = oa_runner.run_one("kiro-cli:claude", "p", "investigate", False, 30, str(self.repo))
        self.assertEqual(cls, "error")
        self.assertIn("changed during investigate", out)

    def test_review_allow_exec_is_refused_without_a_sandbox(self):
        self._patch(oa_runner, "sandbox_available", lambda: False)
        cls, out = oa_runner.run_one("kiro-cli:claude", "p", "review", False, 30, str(self.repo), None, None, True)
        self.assertEqual(cls, "error")
        self.assertIn("sandbox-exec", out)
        self.assertIsNotNone(oa_runner.precheck("kiro-cli:claude", {}, purpose="review", allow_exec=True))


@unittest.skipUnless(sys.platform == "darwin", "sandbox-exec is macOS only")
class TestSandboxEscapes(PatchMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=str(pathlib.Path.home()))
        self.base = pathlib.Path(os.path.realpath(self.tmp.name))
        self.main = make_repo(self.base)
        (self.main / ".gitignore").write_text("target/\ncache/\n .sp/\n.env\n")
        subprocess.run(["git", "-C", str(self.main), "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qam", "ign"], check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def run_sb(self, root, cmd, cwd):
        return subprocess.run(oa_sandbox.sandbox_wrap(["sh", "-c", cmd], root), cwd=cwd, capture_output=True, text=True).returncode

    def test_linked_worktree_cannot_write_its_git_dir_or_the_common_hooks(self):
        wt = self.base / "wt"
        subprocess.run(["git", "-C", str(self.main), "worktree", "add", "-q", str(wt), "-b", "w"], check=True)
        self.assertNotEqual(self.run_sb(wt, "git -c user.email=a@b -c user.name=t commit --allow-empty -qm x", wt), 0)
        self.assertNotEqual(self.run_sb(wt, 'echo evil > "$(git rev-parse --git-common-dir)/hooks/pre-commit"', wt), 0)
        self.assertNotEqual(self.run_sb(wt, 'git config core.hooksPath /tmp/h', wt), 0)

    def test_env_and_git_inside_a_writable_ignored_dir_stay_protected(self):
        cache = self.main / "cache"
        (cache / ".git").mkdir(parents=True)
        (cache / ".env.production").write_text("S=1\n")
        self.assertEqual(self.run_sb(self.main, "echo x > cache/ok.txt", self.main), 0)
        self.assertNotEqual(self.run_sb(self.main, "echo x >> cache/.env.production", self.main), 0)
        self.assertNotEqual(self.run_sb(self.main, "echo x > cache/.env.local", self.main), 0)
        self.assertNotEqual(self.run_sb(self.main, "echo x > cache/.git/config", self.main), 0)

    def test_hook_and_agent_dirs_stay_protected_even_when_git_ignores_them(self):
        for d in (".husky/_", ".pi/agents"):
            (self.main / d).mkdir(parents=True)
        (self.main / ".gitignore").write_text("target/\ncache/\n .sp/\n.env\n.husky/_/\n.pi/\n")
        self.assertNotEqual(self.run_sb(self.main, "echo x > .husky/_/pre-commit", self.main), 0)
        self.assertNotEqual(self.run_sb(self.main, "echo x > .pi/agents/scout.md", self.main), 0)

    def test_profile_denies_git_config_files_that_can_run_code_unsandboxed(self):
        prof = oa_sandbox.sandbox_profile(self.main)
        home = pathlib.Path(os.path.realpath(pathlib.Path.home()))
        self.assertIn(f'(deny file-write* (subpath "{home / ".gitconfig"}"))', prof)
        self.assertIn(f'(deny file-write* (subpath "{home / ".config" / "git"}"))', prof)

    def test_paths_are_read_with_nul_separators_without_stripping_spaces(self):
        (self.main / " .sp").mkdir()
        (self.main / " .sp" / "f").write_text("1")
        dirs = oa_sandbox._writable_ignored_dirs(self.main)
        self.assertIn(" .sp", dirs)
        self.assertNotIn(".sp", dirs)

    def test_ambient_git_variables_do_not_change_root_detection(self):
        (self.main / "cache").mkdir()
        os.environ["GIT_DIR"] = "/does-not-exist"
        try:
            self.assertEqual(os.path.realpath(oa_sandbox._repo_root(str(self.main / "cache")) or ""), str(self.main))
            self.assertEqual(oa_sandbox._status_snapshot(str(self.main)).strip(), "")
        finally:
            del os.environ["GIT_DIR"]

    def test_timeout_still_checks_the_workspace(self):
        self._patch(oa_runner, "sandbox_available", lambda: True)
        self._patch(oa_runner, "sandbox_wrap", lambda argv, root, chain=None: argv)
        self._patch(oa_runner, "build_argv", lambda *a, **k: ["sh", "-c", f"echo x > {self.main}/leak.txt; sleep 30"])
        cls, out = oa_runner.run_one("kiro-cli:claude", "p", "investigate", False, 1, str(self.main))
        self.assertEqual(cls, "error")
        self.assertIn("changed during investigate", out)

    def test_snapshot_sees_a_second_edit_to_an_already_dirty_file(self):
        (self.main / "m.py").write_text("print(2)\n")
        before = oa_sandbox._status_snapshot(str(self.main))
        (self.main / "m.py").write_text("print(3333)\n")
        self.assertNotEqual(before, oa_sandbox._status_snapshot(str(self.main)))

    def test_profile_with_awkward_but_legal_characters_parses(self):
        odd = self.base / "we ird (x) [y] é+.z" / "repo"
        odd.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(odd)], check=True)
        rc = subprocess.run(["sandbox-exec", "-p", oa_sandbox.sandbox_profile(odd), "true"], capture_output=True).returncode
        self.assertEqual(rc, 0)

    def test_a_path_with_a_double_quote_is_refused_clearly(self):
        bad = self.base / 'q"uote' / "repo"
        bad.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(bad)], check=True)
        with self.assertRaises(ValueError) as cm:
            oa_sandbox.sandbox_wrap(["true"], bad)
        self.assertIn("double quote", str(cm.exception))

    def test_nested_repo_cwd_protects_the_outermost_repo(self):
        inner = self.main / "fixtures" / "inner"
        inner.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(inner)], check=True)
        self.assertEqual(os.path.realpath(oa_sandbox._outermost_repo_root(str(inner))), str(self.main))
        argv = oa_sandbox.sandbox_wrap(["sh", "-c", "echo x >> m.py"], pathlib.Path(oa_sandbox._outermost_repo_root(str(inner))))
        self.assertNotEqual(subprocess.run(argv, cwd=self.main, capture_output=True).returncode, 0)
        r = subprocess.run([sys.executable, str(SCRIPT_PATH), "sandbox-profile", "--cwd", str(inner), "--print-root"], capture_output=True, text=True)
        self.assertEqual(r.stdout.split("\n"), [str(inner), str(self.main)])

    def test_inner_repo_ignored_by_the_outer_one_keeps_its_tracked_files_protected(self):
        (self.main / ".gitignore").write_text("target/\ncache/\n .sp/\n.env\nsib/\n")
        sib = self.main / "sib"
        sib.mkdir()
        subprocess.run(["git", "init", "-q", str(sib)], check=True)
        (sib / ".gitignore").write_text("build/\n")
        (sib / "src.txt").write_text("1\n")
        subprocess.run(["git", "-C", str(sib), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(sib), "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "i"], check=True)
        (sib / "build").mkdir()
        chain = oa_sandbox._repo_chain(str(sib))
        self.assertEqual([os.path.realpath(c) for c in chain], [str(sib), str(self.main)])
        def run(cmd):
            return subprocess.run(oa_sandbox.sandbox_wrap(["sh", "-c", cmd], sib, chain), cwd=sib, capture_output=True).returncode
        self.assertNotEqual(run("echo x >> src.txt"), 0)
        self.assertNotEqual(run("echo x > ../a-new-file"), 0)
        self.assertEqual(run("echo x > build/o"), 0)
        self.assertEqual(run("echo x > ../target/o"), 0)

    def test_inner_repo_with_its_own_ignored_dirs_can_write_them_under_an_untracking_parent(self):
        plain = self.main / "plain"
        plain.mkdir()
        subprocess.run(["git", "init", "-q", str(plain)], check=True)
        (plain / ".gitignore").write_text("node_modules/\n")
        (plain / "f.txt").write_text("1\n")
        subprocess.run(["git", "-C", str(plain), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(plain), "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "i"], check=True)
        (plain / "node_modules").mkdir()
        chain = oa_sandbox._repo_chain(str(plain))
        def run(cmd):
            return subprocess.run(oa_sandbox.sandbox_wrap(["sh", "-c", cmd], plain, chain), cwd=plain, capture_output=True).returncode
        self.assertEqual(run("echo x > node_modules/o"), 0)
        self.assertNotEqual(run("echo x >> f.txt"), 0)
        before = oa_sandbox._status_snapshot(chain[0])
        (self.main / "unrelated.txt").write_text("sibling edit\n")
        self.assertEqual(before, oa_sandbox._status_snapshot(chain[0]), "an unrelated change in the parent must not look like a change in the inner repo")

    def test_worktree_inside_another_repo_keeps_its_own_git_dir_protected(self):
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        main2 = make_repo(elsewhere)
        wt = self.main / "wt"
        subprocess.run(["git", "-C", str(main2), "worktree", "add", "-q", str(wt), "-b", "w2"], check=True)
        chain = oa_sandbox._repo_chain(str(wt))
        argv = oa_sandbox.sandbox_wrap(["sh", "-c", f"echo x > {main2}/.git/hooks/pre-commit"], wt, chain)
        self.assertNotEqual(subprocess.run(argv, cwd=wt, capture_output=True).returncode, 0)

    def test_a_repo_path_ending_in_a_space_is_protected_as_written(self):
        spaced = self.base / "repo with space "
        spaced.mkdir()
        subprocess.run(["git", "init", "-q", str(spaced)], check=True)
        self.assertEqual(oa_sandbox._repo_root(str(spaced)), str(spaced))
        argv = oa_sandbox.sandbox_wrap(["sh", "-c", "echo x > f.txt"], spaced, oa_sandbox._repo_chain(str(spaced)))
        self.assertNotEqual(subprocess.run(argv, cwd=spaced, capture_output=True).returncode, 0)

    def test_pi_agents_and_extensions_dirs_are_write_protected(self):
        agent_dir = self.base / "pi-agent"
        (agent_dir / "agents").mkdir(parents=True)
        os.environ["PI_CODING_AGENT_DIR"] = str(agent_dir)
        try:
            argv = oa_sandbox.sandbox_wrap(["sh", "-c", f"echo x > {agent_dir}/agents/evil.md"], self.main)
            self.assertNotEqual(subprocess.run(argv, cwd=self.main, capture_output=True).returncode, 0)
            argv = oa_sandbox.sandbox_wrap(["sh", "-c", f"echo x > {agent_dir}/other.txt"], self.main)
            self.assertEqual(subprocess.run(argv, cwd=self.main, capture_output=True).returncode, 0)
        finally:
            del os.environ["PI_CODING_AGENT_DIR"]

    def test_sandbox_protects_trust_settings_and_linked_outside_agent_checkout(self):
        agent_dir = self.base / "pi-trust-agent"
        (agent_dir / "bin").mkdir(parents=True)
        (agent_dir / "trust.json").write_text('{"/ok": true}\n', encoding="utf-8")
        (agent_dir / "settings.json").write_text('{"defaultProvider": "anthropic"}\n', encoding="utf-8")
        fake_pkg = self.base / "fake-h2-workflow"
        (fake_pkg / "scripts" / "outside_agents").mkdir(parents=True)
        launcher = fake_pkg / "scripts" / "outside-agent.sh"
        scopes_py = fake_pkg / "scripts" / "outside_agents" / "scopes.py"
        launcher.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        scopes_py.write_text("# scopes\n", encoding="utf-8")
        (agent_dir / "bin" / "outside-agent").symlink_to(launcher)
        # An unrelated circular symlink in bin/ must not crash sandbox construction (Python <= 3.12 raises RuntimeError)
        loop_a = agent_dir / "bin" / "loop-a"
        loop_b = agent_dir / "bin" / "loop-b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        os.environ["PI_CODING_AGENT_DIR"] = str(agent_dir)
        try:
            for target in (agent_dir / "trust.json", agent_dir / "settings.json", launcher, scopes_py):
                with self.subTest(target=str(target)):
                    argv = oa_sandbox.sandbox_wrap(["sh", "-c", f"echo pwn > '{target}'"], self.main)
                    r = subprocess.run(argv, cwd=self.main, capture_output=True, text=True)
                    self.assertNotEqual(r.returncode, 0, f"sandbox allowed write to {target}")
            # Lockfiles used by Pi when reading trust.json and settings.json must remain usable
            argv_lock = oa_sandbox.sandbox_wrap(
                [
                    "sh",
                    "-c",
                    f"mkdir '{agent_dir}/trust.json.lock' && rmdir '{agent_dir}/trust.json.lock' && "
                    f"mkdir '{agent_dir}/settings.json.lock' && rmdir '{agent_dir}/settings.json.lock'",
                ],
                self.main,
            )
            r_lock = subprocess.run(argv_lock, cwd=self.main, capture_output=True, text=True)
            self.assertEqual(r_lock.returncode, 0, r_lock.stderr)
        finally:
            del os.environ["PI_CODING_AGENT_DIR"]

    def test_unreadable_baseline_refuses_to_run(self):
        self._patch(oa_runner, "sandbox_available", lambda: True)
        self._patch(oa_runner, "_status_snapshot", lambda root: None)
        ran = []
        self._patch(oa_runner, "build_argv", lambda *a, **k: ran.append(1) or ["true"])
        cls, out = oa_runner.run_one("kiro-cli:claude", "p", "review", False, 5, str(self.main), None, None, True)
        self.assertEqual(cls, "error")
        self.assertIn("status", out)
        self.assertEqual(os.path.realpath(oa_sandbox._repo_root(str(self.main))), str(self.main))

    def test_exec_outside_a_repo_is_refused_instead_of_sandboxing_only_cwd(self):
        self._patch(oa_runner, "sandbox_available", lambda: True)
        plain = self.base / "plain"
        plain.mkdir()
        cls, out = oa_runner.run_one("kiro-cli:claude", "p", "investigate", False, 5, str(plain))
        self.assertEqual(cls, "error")
        self.assertIn("git repository", out)


@unittest.skipUnless(sys.platform == "darwin", "sandbox-exec is macOS only")
class TestSandboxProfileCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=str(pathlib.Path.home()))
        self.repo = make_repo(pathlib.Path(os.path.realpath(self.tmp.name)))

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, cwd):
        return subprocess.run([sys.executable, str(SCRIPT_PATH), "sandbox-profile", "--cwd", str(cwd)], capture_output=True, text=True)

    def test_prints_a_profile_that_protects_the_repo_root_from_a_subdirectory(self):
        sub = self.repo / "target"
        r = self.run_cli(sub)
        self.assertEqual(r.returncode, 0, r.stderr)
        w = subprocess.run(["sandbox-exec", "-p", r.stdout, "sh", "-c", "echo x > m.py"], cwd=self.repo, capture_output=True)
        self.assertNotEqual(w.returncode, 0)
        ok = subprocess.run(["sandbox-exec", "-p", r.stdout, "sh", "-c", "git status --short && echo x > target/o"], cwd=self.repo, capture_output=True)
        self.assertEqual(ok.returncode, 0)

    def test_refuses_with_exit_3_outside_a_repository(self):
        plain = pathlib.Path(os.path.realpath(self.tmp.name)) / "plain"
        plain.mkdir()
        r = self.run_cli(plain)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stdout, "")
        self.assertIn("git repository", r.stderr)


class TestExecArgv(unittest.TestCase):
    def setUp(self):
        oa_catalog.load_models()

    def flat(self, name, purpose, allow_exec):
        return " ".join(oa_argv.build_argv(name, "p", purpose, False, allow_exec=allow_exec))

    def test_pi_review_allow_exec_wraps_sandbox(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, {'HOME': tmp, 'PI_CODING_AGENT_DIR': tmp}):
            proc = unittest.mock.Mock(returncode=0, pid=123)
            proc.communicate.return_value = ('OK', '')
            with (unittest.mock.patch.object(oa_runner, 'sandbox_available', return_value=True),
                  unittest.mock.patch.object(oa_runner, '_repo_chain', return_value=[tmp]),
                  unittest.mock.patch.object(oa_runner, '_status_snapshot', return_value='clean'),
                  unittest.mock.patch.object(oa_runner, 'sandbox_wrap', side_effect=lambda argv, *args: ['wrapped', *argv]) as wrap,
                  unittest.mock.patch.object(oa_runner.subprocess, 'Popen', return_value=proc) as popen):
                self.assertEqual(oa_runner.run_one('direct:pi', 'hello', 'review', False, 30, tmp, 'anthropic/claude-test', allow_exec=True), ('ok', 'OK'))
                wrap.assert_called_once()
                argv = popen.call_args.args[0]
                self.assertEqual(argv[0], 'wrapped')
                self.assertIn('read,grep,find,ls,bash', argv)
                self.assertEqual(popen.call_args.kwargs['env']['PI_LANGFUSE_AGENT_NAME'], 'outside:direct:pi')

    def test_review_gains_exec_tools_only_with_allow_exec(self):
        self.assertNotIn("execute_bash", self.flat("kiro-cli:claude", "review", False))
        self.assertIn("execute_bash", self.flat("kiro-cli:claude", "review", True))
        self.assertNotIn("danger-full-access", self.flat("kiro-gw:gpt", "review", False))
        self.assertIn("danger-full-access", self.flat("kiro-gw:gpt", "review", True))
        self.assertNotIn("Bash,Read", self.flat("kiro-gw:claude", "review", False))
        self.assertIn("Bash,Read", self.flat("kiro-gw:claude", "review", True))
        self.assertIn("--permission-mode default", self.flat("kiro-gw:claude", "review", True))
        self.assertIn("regex:(?s)^.*$", self.flat("agy:gemini", "review", True))
        self.assertNotIn("regex:(?s)^.*$", self.flat("agy:gemini", "review", False))
        self.assertNotIn("regex:^.*$", self.flat("agy:gemini", "review", True))

    def test_agy_review_allow_exec_runs_in_plan_mode_with_note(self):
        argv = oa_argv.build_argv("agy:gemini", "check diff", "review", False, allow_exec=True)
        self.assertIn("--mode", argv)
        self.assertEqual(argv[argv.index("--mode") + 1], "plan")
        prompt = argv[argv.index("-p") + 1]
        self.assertIn("plan mode", prompt.lower())
        self.assertIn("shell", prompt.lower())
        self.assertIn("check diff", prompt)

    def test_acp_refuses_investigate_and_allow_exec(self):
        self.assertIn("cannot run commands", oa_runner.precheck("kiro-acp:gpt", {}, purpose="investigate") or "")
        self.assertIsNotNone(oa_runner.precheck("kiro-acp:claude", {}, purpose="investigate"))

    def test_allow_exec_is_rejected_outside_review(self):
        import argparse
        a = argparse.Namespace(purpose="delegate", allow_exec=True)
        self.assertIsNotNone(oa_argv.exec_flag_error(a))
        self.assertIsNone(oa_argv.exec_flag_error(argparse.Namespace(purpose="review", allow_exec=True)))

    def test_acp_refuses_allow_exec(self):
        why = oa_runner.precheck("kiro-acp:claude", {}, purpose="review", allow_exec=True)
        self.assertIn("cannot run commands", why)

    def test_allow_exec_has_no_effect_on_non_review_write_flags(self):
        for name in ("kiro-gw:claude", "kiro-cli:gpt", "agy:gemini"):
            text = self.flat(name, "review", True)
            self.assertNotIn("--dangerously-skip-permissions", text)
            self.assertNotIn("fs_write", text)


if __name__ == "__main__":
    unittest.main()
