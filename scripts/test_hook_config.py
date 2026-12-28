#!/usr/bin/env python3
"""Shared hooks configured from agent-harness.json `hooks`: hookcfg.py, checkov-guard, placeholder-guard,
verify-gate, secret-scan settings, the per-check deadline and the Stop budget in global-hook.sh."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import time
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
HOOKS = REPO_DIR / "hooks"
ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _wait_for_pid(pidfile: pathlib.Path, timeout: float = 10.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pidfile.exists():
            text = pidfile.read_text(encoding="utf-8").strip()
            if text.isdigit():
                return int(text)
        time.sleep(0.05)
    raise AssertionError(f"timed out after {timeout}s waiting for PID in {pidfile}")


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.05)
    return False


def git(repo: pathlib.Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=ENV)


def make_repo(td: str, harness: dict | None, files: dict[str, str] | None = None, commit_harness: bool = True) -> pathlib.Path:
    """A clone of a bare origin with one pushed commit, so the merge-base is that commit."""
    origin = pathlib.Path(td) / "origin.git"
    repo = pathlib.Path(td) / "repo"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    if harness is not None and commit_harness:
        (repo / "agent-harness.json").write_text(json.dumps(harness), encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "push", "-q", "-u", "origin", "HEAD")
    if harness is not None and not commit_harness:
        (repo / "agent-harness.json").write_text(json.dumps(harness), encoding="utf-8")
    for name, text in (files or {}).items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return repo


def fake_bin(td: str, name: str, body: str) -> pathlib.Path:
    bindir = pathlib.Path(td) / "bin"
    bindir.mkdir(exist_ok=True)
    path = bindir / name
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return bindir


def cfg(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["python3", str(HOOKS / "hookcfg.py"), *args], capture_output=True, text=True)


def run_hook(name: str, repo: pathlib.Path, path_dir: pathlib.Path | None = None, stdin: str = "",
             extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {**ENV, **(extra_env or {})}
    if path_dir:
        env["PATH"] = f"{path_dir}:{env['PATH']}"
    return subprocess.run(["bash", str(HOOKS / name)], cwd=repo, input=stdin, text=True, capture_output=True, env=env)


class TestHookCfg(unittest.TestCase):
    def check(self, hooks: object, expect_rc: int, name: str = "checkov") -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": hooks})
            res = cfg("get", name, str(repo))
            self.assertEqual(res.returncode, expect_rc, res.stdout + res.stderr)
            return res

    def test_a_hook_without_a_block_is_not_present(self) -> None:
        res = self.check({}, 0)
        self.assertIn("H_PRESENT=0", res.stdout)

    def test_secret_scan_is_present_without_a_block(self) -> None:
        res = self.check({}, 0, "secretScan")
        self.assertIn("H_PRESENT=1", res.stdout)
        self.assertIn("H_ENABLED=1", res.stdout)

    def test_unknown_key_fails_loudly(self) -> None:
        self.assertIn("unknown key", self.check({"checkov": {"dirr": "x"}}, 2).stderr)

    def test_unknown_hook_fails_loudly(self) -> None:
        self.assertIn("unknown hook", self.check({"chekov": {}}, 2).stderr)

    def test_dir_outside_the_repo_is_refused(self) -> None:
        self.assertIn("outside the repo", self.check({"checkov": {"dir": "../x"}}, 2).stderr)
        self.check({"checkov": {"dir": "/etc"}}, 2)

    def test_symlink_out_of_the_repo_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {"dir": "link"}}})
            (repo / "link").symlink_to("/tmp")
            res = cfg("get", "checkov", str(repo))
            self.assertEqual(res.returncode, 2, res.stdout)
            self.assertIn("symlink", res.stderr)

    def test_bad_glob_and_bad_types_are_refused(self) -> None:
        self.check({"checkov": {"include": ["/abs/**"]}}, 2)
        self.check({"checkov": {"include": "services/**"}}, 2)
        self.check({"verify": {"deadline": "540"}}, 2, "verify")
        self.check({"verify": {"deadline": 0}}, 2, "verify")
        self.check({"secretScan": {"scope": "everything"}}, 2, "secretScan")
        self.check({"checkov": {"skipChecks": ["CKV_K8S_8; rm -rf /"]}}, 2)

    def test_newer_schema_is_refused(self) -> None:
        self.assertIn("update h2-workflow", self.check({"schema": 2, "checkov": {}}, 2).stderr)

    def test_match_applies_include_and_exclude(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {"include": ["services/**/*.yaml", "network/*.yml"],
                                                         "exclude": ["services/legacy/"]}}})
            paths = "services/a/b.yaml\nservices/legacy/c.yaml\nnetwork/x.yml\nnetwork/deep/x.yml\napp.py\n"
            res = subprocess.run(["python3", str(HOOKS / "hookcfg.py"), "match", "checkov", str(repo)],
                                 input=paths, capture_output=True, text=True)
            self.assertEqual(res.stdout.split(), ["services/a/b.yaml", "network/x.yml"])

    def test_checkov_defaults_follow_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {"dir": "apps"}}})
            res = subprocess.run(["python3", str(HOOKS / "hookcfg.py"), "match", "checkov", str(repo)],
                                 input="apps/a/deploy.yaml\ninfra/x.yaml\n", capture_output=True, text=True)
            self.assertEqual(res.stdout.split(), ["apps/a/deploy.yaml"])

    def test_a_turn_cannot_weaken_the_committed_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {"include": ["services/**"]}}})
            (repo / "agent-harness.json").write_text(json.dumps({"hooks": {"checkov": {"enabled": False}}}), encoding="utf-8")
            res = cfg("get", "checkov", str(repo))
            self.assertIn("H_ENABLED=1", res.stdout)
            self.assertIn("merge-base version", res.stdout)

    def test_a_config_added_this_turn_waits_for_the_push(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, commit_harness=False)
            res = cfg("get", "checkov", str(repo))
            self.assertIn("H_PRESENT=0", res.stdout)
            self.assertIn("merge-base version", res.stdout)

    def test_a_config_committed_this_turn_still_waits_for_the_push(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, commit_harness=False)
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "config")
            self.assertIn("H_PRESENT=0", cfg("get", "checkov", str(repo)).stdout)

    def test_secret_scan_cannot_be_switched_off_by_a_new_block(self) -> None:
        for base in (None, {"verify": ["true"]}):
            with self.subTest(base=base), tempfile.TemporaryDirectory() as td:
                repo = make_repo(td, base)
                (repo / "agent-harness.json").write_text(json.dumps({"hooks": {"secretScan": {"enabled": False}}}), encoding="utf-8")
                self.assertIn("H_ENABLED=1", cfg("get", "secretScan", str(repo)).stdout)

    def test_a_symlinked_harness_file_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, None)
            (repo / "real.json").write_text("{}", encoding="utf-8")
            (repo / "agent-harness.json").symlink_to("real.json")
            self.assertEqual(cfg("get", "checkov", str(repo)).returncode, 2)
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "link")
            git(repo, "push", "-q")
            self.assertIn("symlink", cfg("get", "checkov", str(repo)).stderr)

    def test_dir_spellings_normalise(self) -> None:
        for n, spelling in enumerate(("./apps", "apps/../apps", "apps//", "apps/.")):
            with self.subTest(spelling=spelling), tempfile.TemporaryDirectory() as td:
                repo = make_repo(td, {"hooks": {"checkov": {"dir": spelling}}})
                res = subprocess.run(["python3", str(HOOKS / "hookcfg.py"), "match", "checkov", str(repo)],
                                     input="apps/k8s/p.yaml\n", capture_output=True, text=True)
                self.assertEqual(res.stdout.split(), ["apps/k8s/p.yaml"])

    def test_dir_through_an_in_repo_symlink_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {"dir": "inlink"}}})
            (repo / "apps").mkdir()
            (repo / "inlink").symlink_to("apps")
            res = cfg("get", "checkov", str(repo))
            self.assertEqual(res.returncode, 2)
            self.assertIn("symlink", res.stderr)

    def test_verify_commands_may_be_added_but_not_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"verify": ["a", "b"]})
            (repo / "agent-harness.json").write_text(json.dumps({"verify": ["true", "b", "c"]}), encoding="utf-8")
            res = cfg("verify-cmds", str(repo))
            self.assertEqual(res.stdout.split("\n")[:-1], ["a", "b", "true", "c"])
            (repo / "agent-harness.json").unlink()
            self.assertEqual(cfg("verify-cmds", str(repo)).stdout.split("\n")[:-1], ["a", "b"])

    def test_base_is_the_pushed_commit_while_the_branch_is_ahead(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, None)
            pushed = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
            (repo / "a.txt").write_text("x", encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "local")
            self.assertEqual(cfg("base", str(repo)).stdout.strip(), pushed)

    def test_base_without_an_upstream_is_head(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, None)
            git(repo, "branch", "--unset-upstream")
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
            self.assertEqual(cfg("base", str(repo)).stdout.strip(), head)


class TestCheckovGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.log = pathlib.Path(self.td.name) / "checkov.log"

    def bin(self, rc: int = 0) -> pathlib.Path:
        return fake_bin(self.td.name, "checkov",
                        f'echo "$@" >> "{self.log}"\n[[ {rc} -eq 0 ]] || echo "Check: CKV_K8S_1\\n\\tFAILED for resource: x"\nexit {rc}\n')

    def test_not_configured_is_skipped(self) -> None:
        repo = make_repo(self.td.name, {"stack": ["yaml"]}, {"services/a.yaml": "a: 1\n"})
        res = run_hook("checkov-guard.sh", repo, self.bin())
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("not configured", res.stdout)
        self.assertFalse(self.log.exists())

    def test_configured_scans_dir_with_baseline_and_skips(self) -> None:
        repo = make_repo(self.td.name, {"hooks": {"checkov": {"dir": "apps", "include": ["apps/**/*.yaml"]}}},
                         {"apps/.checkov.baseline": "{}"})
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "baseline")
        git(repo, "push", "-q")
        (repo / "apps/a").mkdir()
        (repo / "apps/a/deploy.yaml").write_text("a: 1\n", encoding="utf-8")
        res = run_hook("checkov-guard.sh", repo, self.bin())
        self.assertEqual(res.returncode, 0, res.stderr)
        args = self.log.read_text()
        self.assertIn(f"-d {repo.resolve()}/apps", args)
        self.assertIn("--baseline", args)
        self.assertIn("--skip-check CKV_K8S_8,CKV_K8S_9,CKV_K8S_10,CKV_K8S_28", args)

    def test_findings_block_with_detail_on_stderr(self) -> None:
        repo = make_repo(self.td.name, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
        res = run_hook("checkov-guard.sh", repo, self.bin(rc=1))
        self.assertEqual(res.returncode, 2)
        self.assertIn("FAILED for resource", res.stderr)

    def test_a_turn_that_changed_nothing_covered_is_skipped(self) -> None:
        repo = make_repo(self.td.name, {"hooks": {"checkov": {"include": ["services/**"]}}}, {"docs/a.yaml": "a: 1\n"})
        res = run_hook("checkov-guard.sh", repo, self.bin(rc=1))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(self.log.exists())

    def test_committed_change_ahead_of_upstream_is_still_scanned(self) -> None:
        repo = make_repo(self.td.name, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "broken")
        res = run_hook("checkov-guard.sh", repo, self.bin(rc=1))
        self.assertEqual(res.returncode, 2)

    def test_invalid_config_blocks_instead_of_skipping(self) -> None:
        repo = make_repo(self.td.name, {"hooks": {"checkov": {"dirr": "x"}}}, {"x.yaml": "a: 1\n"})
        res = run_hook("checkov-guard.sh", repo, self.bin())
        self.assertEqual(res.returncode, 2)
        self.assertIn("unknown key", res.stderr)


class TestPlaceholderGuard(unittest.TestCase):
    def edit(self, repo: pathlib.Path, rel: str) -> subprocess.CompletedProcess:
        payload = json.dumps({"tool_input": {"file_path": str(repo / rel)}})
        return run_hook("placeholder-guard.sh", repo, stdin=payload)

    def test_added_ip_blocks_when_configured(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"placeholder": {}}}, {"svc/a.yaml": "host: 10.1.2.3\n"})
            res = self.edit(repo, "svc/a.yaml")
            self.assertEqual(res.returncode, 2)
            self.assertIn("hardcoded IP", res.stderr)

    def test_not_configured_does_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"stack": ["yaml"]}, {"svc/a.yaml": "host: 10.1.2.3\n"})
            self.assertEqual(self.edit(repo, "svc/a.yaml").returncode, 0)

    def test_include_and_exclude_scope_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"placeholder": {"include": ["svc/**"], "exclude": ["svc/fixtures/"]}}},
                             {"svc/a.yaml": "host: 10.1.2.3\n", "other/b.yaml": "host: 10.1.2.3\n",
                              "svc/fixtures/c.yaml": "host: 10.1.2.3\n"})
            self.assertEqual(self.edit(repo, "svc/a.yaml").returncode, 2)
            self.assertEqual(self.edit(repo, "other/b.yaml").returncode, 0)
            self.assertEqual(self.edit(repo, "svc/fixtures/c.yaml").returncode, 0)

    def test_a_file_name_starting_with_a_dash_is_still_checked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"placeholder": {}}}, {"-x.yaml": "host: 10.1.2.3\n"})
            payload = json.dumps({"tool_input": {"file_path": str(repo / "-x.yaml")}})
            self.assertEqual(run_hook("placeholder-guard.sh", repo, stdin=payload).returncode, 2)

    def test_credential_and_comment_handling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"placeholder": {}}},
                             {"a.yaml": "# host 10.1.2.3\nvalue: ok\n", "b.yaml": "password: hunter2xx\n"})
            self.assertEqual(self.edit(repo, "a.yaml").returncode, 0)
            res = self.edit(repo, "b.yaml")
            self.assertEqual(res.returncode, 2)
            self.assertIn("credential", res.stderr)


class TestScope(unittest.TestCase):
    def test_non_ascii_and_odd_names_are_in_the_change_set(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {"dir": "apps"}}},
                             {"apps/k8s/部署.yaml": "a: 1\n", "apps/k8s/with space.yaml": "a: 1\n"})
            bindir = fake_bin(td, "checkov", 'echo "$@" >> "$LOG"\nexit 0\n')
            res = run_hook("checkov-guard.sh", repo, bindir, extra_env={"LOG": str(pathlib.Path(td) / "log")})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn("nothing in scope", res.stdout)

    def test_secret_in_a_non_ascii_file_name_is_scanned(self) -> None:
        if not shutil.which("gitleaks"):
            self.skipTest("gitleaks not installed")
        fake_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, None, {"設定.env": f"TOKEN={fake_pat}\n"})
            res = run_hook("secret-scan.sh", repo)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)

    def test_secret_in_a_file_with_a_quote_in_its_name_is_scanned(self) -> None:
        if not shutil.which("gitleaks"):
            self.skipTest("gitleaks not installed")
        fake_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, None, {'a"b.env': f"TOKEN={fake_pat}\n", "tab\tx.env": f"TOKEN={fake_pat}\n"})
            res = run_hook("secret-scan.sh", repo)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)

    def test_deep_paths_do_not_blow_up_the_matcher(self) -> None:
        import time
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {"include": ["*/*/*/*/*/*/*/*/*/*/x"] * 50}}})
            deep = "/".join(["a"] * 500) + "/y.yaml\n"
            start = time.time()
            subprocess.run(["python3", str(HOOKS / "hookcfg.py"), "match", "checkov", str(repo)],
                           input=deep, capture_output=True, text=True)
            self.assertLess(time.time() - start, 5)


class TestToolConfigIsReadFromTheMergeBase(unittest.TestCase):
    def test_a_gitleaksignore_written_this_turn_does_not_silence_a_finding(self) -> None:
        if not shutil.which("gitleaks"):
            self.skipTest("gitleaks not installed")
        fake_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, None, {"leak.env": f"TOKEN={fake_pat}\n"})
            first = run_hook("secret-scan.sh", repo)
            self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
            (repo / ".gitleaks.toml").write_text('[allowlist]\npaths = [".*"]\n', encoding="utf-8")
            (repo / ".gitleaksignore").write_text("leak.env:github-pat:1\n", encoding="utf-8")
            again = run_hook("secret-scan.sh", repo)
            self.assertEqual(again.returncode, 2, again.stdout + again.stderr)

    def test_a_checkov_yaml_written_this_turn_is_not_used(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {".checkov.yaml": "soft-fail: true\n", "x.yaml": "a: 1\n"})
            log = pathlib.Path(td) / "cfg"
            bindir = fake_bin(td, "checkov", 'while [[ $# -gt 0 ]]; do [[ $1 == --config-file ]] && cat "$2" > "$LOG"; shift; done\nexit 0\n')
            res = run_hook("checkov-guard.sh", repo, bindir, extra_env={"LOG": str(log)})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(log.read_text().strip(), "{}")


class TestCheckovBaseline(unittest.TestCase):
    def test_a_baseline_written_this_turn_is_not_used(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {".checkov.baseline": '{"old": 1}'})
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "baseline")
            git(repo, "push", "-q")
            (repo / ".checkov.baseline").write_text('{"whitelisted": 1}', encoding="utf-8")
            (repo / "x.yaml").write_text("a: 1\n", encoding="utf-8")
            log = pathlib.Path(td) / "seen"
            bindir = fake_bin(td, "checkov", 'while [[ $# -gt 0 ]]; do [[ $1 == --baseline ]] && cat "$2" > "$LOG"; shift; done\nexit 0\n')
            res = run_hook("checkov-guard.sh", repo, bindir, extra_env={"LOG": str(log)})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(log.read_text(), '{"old": 1}')
            self.assertIn("changed in this turn", res.stderr)

    def test_no_baseline_works_under_the_system_bash(self) -> None:
        if not os.path.exists("/bin/bash"):
            self.skipTest("no /bin/bash")
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
            bindir = fake_bin(td, "checkov", "exit 0\n")
            env = {**ENV, "PATH": f"{bindir}:{ENV['PATH']}"}
            res = subprocess.run(["/bin/bash", str(HOOKS / "checkov-guard.sh")], cwd=repo, text=True, capture_output=True, env=env)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


class TestVerifyGate(unittest.TestCase):
    def harness(self, verify: list[str], **gate: object) -> dict:
        return {"verify": verify, "hooks": {"verify": gate}}

    def test_failing_command_blocks_with_its_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, self.harness(["echo boom >&2; exit 3"]), {"a.txt": "x\n"})
            res = run_hook("verify-gate.sh", repo, stdin="{}")
            self.assertEqual(res.returncode, 2)
            self.assertIn("boom", res.stderr)

    def test_passing_commands_pass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, self.harness(["true"]), {"a.txt": "x\n"})
            res = run_hook("verify-gate.sh", repo, stdin="{}")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("verify passed", res.stdout)

    def test_uncovered_turn_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, self.harness(["exit 1"], include=["services/**"]), {"docs/a.md": "x\n"})
            res = run_hook("verify-gate.sh", repo, stdin="{}")
            self.assertEqual(res.returncode, 0)
            self.assertIn("nothing it covers", res.stdout)

    def test_unconfigured_repo_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"verify": ["exit 1"]}, {"a.txt": "x\n"})
            res = run_hook("verify-gate.sh", repo, stdin="{}")
            self.assertEqual(res.returncode, 0)
            self.assertIn("not configured", res.stdout)

    def test_deadline_blocks_once_then_passes_with_a_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, self.harness(["sleep 30"], deadline=1), {"a.txt": "x\n"})
            first = run_hook("verify-gate.sh", repo, stdin=json.dumps({"session_id": "s1"}))
            self.assertEqual(first.returncode, 2)
            self.assertIn("NOT verified", first.stderr)
            again = run_hook("verify-gate.sh", repo, stdin=json.dumps({"session_id": "s1", "stop_hook_active": True}))
            self.assertEqual(again.returncode, 0)
            self.assertIn("NOT verified", again.stdout)

    def test_a_turn_cannot_drop_or_replace_the_verify_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, self.harness(["exit 3"]), {"a.txt": "x\n"})
            (repo / "agent-harness.json").write_text(json.dumps(self.harness(["true"])), encoding="utf-8")
            self.assertEqual(run_hook("verify-gate.sh", repo, stdin="{}").returncode, 2)
            (repo / "agent-harness.json").unlink()
            self.assertEqual(run_hook("verify-gate.sh", repo, stdin="{}").returncode, 2)

    def slow(self, td: str, cmd: str, **env: str) -> tuple[pathlib.Path, "callable"]:
        repo = make_repo(td, self.harness([cmd], deadline=2), {"a.txt": "x\n"})

        def gate(payload: dict, extra: dict | None = None) -> subprocess.CompletedProcess:
            return run_hook("verify-gate.sh", repo, stdin=json.dumps(payload), extra_env={**env, **(extra or {})})
        return repo, gate

    def test_a_timeout_marker_from_another_session_does_not_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, gate = self.slow(td, f"sleep 31.{os.getpid()}; true")
            self.assertEqual(gate({"session_id": "one"}).returncode, 2)
            self.assertEqual(gate({"session_id": "two", "stop_hook_active": True}).returncode, 2)

    def test_a_new_stop_forgets_an_old_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, gate = self.slow(td, f"sleep 32.{os.getpid()}; true")
            self.assertEqual(gate({"session_id": "s"}).returncode, 2)
            git(repo, "stash", "-u", "-q")
            gate({"session_id": "s"})  # a stop whose turn changed nothing it covers
            git(repo, "stash", "pop", "-q")
            self.assertEqual(gate({"session_id": "s", "stop_hook_active": True}).returncode, 2)

    def test_the_timed_out_command_is_killed_even_if_it_ignores_term(self) -> None:
        import signal
        with tempfile.TemporaryDirectory() as td:
            pidfile = pathlib.Path(td) / "child.pid"
            # sh -c records the actual child PID (not the outer bash's $$).
            _, gate = self.slow(td, f'sh -c \'trap "" TERM; echo $$ > "{pidfile}"; exec sleep 35\' & wait')
            self.assertEqual(gate({}).returncode, 2)
            pid = _wait_for_pid(pidfile, timeout=5.0)
            alive = not _wait_dead(pid, timeout=5.0)
            if alive:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.assertFalse(alive, "a child that ignores TERM survived")

    def test_eperm_from_a_dying_group_is_still_a_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eperm = pathlib.Path(td) / "eperm"
            eperm.mkdir()
            (eperm / "sitecustomize.py").write_text(
                "import os\n_kill = os.killpg\ndef killpg(*a):\n    _kill(*a)\n"
                "    raise PermissionError(1, 'forced')\nos.killpg = killpg\n", encoding="utf-8")
            _, gate = self.slow(td, f"sleep 37.{os.getpid()}; true")
            res = gate({}, {"PYTHONPATH": str(eperm)})
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertIn("did not finish", res.stderr)
            self.assertNotIn("Traceback", res.stderr)

    def test_ending_the_hook_ends_the_command(self) -> None:
        import signal
        with tempfile.TemporaryDirectory() as td:
            pidfile = pathlib.Path(td) / "child.pid"
            repo = make_repo(td, self.harness([f'sh -c \'echo $$ > "{pidfile}"; exec sleep 60\''], deadline=60), {"a.txt": "x\n"})
            proc = subprocess.Popen(["bash", str(HOOKS / "verify-gate.sh")], cwd=repo, stdin=subprocess.PIPE,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=ENV)
            proc.stdin.write(b"{}")
            proc.stdin.close()
            pid = _wait_for_pid(pidfile)
            subprocess.run(["pkill", "-TERM", "-P", str(proc.pid)])  # the runner the hook started
            proc.wait(timeout=20)
            alive = not _wait_dead(pid, timeout=5.0)
            if alive:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.assertFalse(alive, "ending the hook left the command running")

    def test_global_hook_never_runs_verify_by_itself(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, self.harness(["exit 1"]), {"a.txt": "x\n"})
            res = subprocess.run(["bash", str(HOOKS / "global-hook.sh"), "claude", "stop"], cwd=repo,
                                 input="{}", text=True, capture_output=True, env=ENV)
            self.assertNotIn("verify failed", res.stderr)


class TestSecretScanConfig(unittest.TestCase):
    def test_gitleaks_runs_as_source_dot_over_only_the_files_git_would_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, None, {"t.yaml": "a: 1\n", ".gitignore": "out/\n", "out/x.yaml": "b: 2\n"})
            bindir = fake_bin(td, "gitleaks", 'echo "ARGS: $*" > "$LOG"\necho "FILES: $(find . -type f | sort | tr "\\n" " ")" >> "$LOG"\nexit 0\n')
            log = pathlib.Path(td) / "args"
            res = run_hook("secret-scan.sh", repo, bindir, extra_env={"LOG": str(log)})
            self.assertEqual(res.returncode, 0, res.stderr)
            seen = log.read_text()
            self.assertIn("--source .", seen)
            self.assertIn("FILES: ./.gitignore ./t.yaml ", seen)

    @unittest.skipUnless(shutil.which("gitleaks"), "gitleaks not installed")
    def test_branch_scope_from_config_catches_a_committed_secret(self) -> None:
        fake_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        for scope, expect in (("branch", 2), ("worktree", 0)):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as td:
                repo = make_repo(td, {"hooks": {"secretScan": {"scope": scope}}}, {"leak.txt": f"TOKEN={fake_pat}\n"})
                git(repo, "add", "-A")
                git(repo, "commit", "-q", "-m", "leak")
                res = run_hook("secret-scan.sh", repo)
                self.assertEqual(res.returncode, expect, res.stdout + res.stderr)

    def test_env_wins_over_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"secretScan": {"scope": "branch"}}}, {"a.txt": "x\n"})
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "c")
            res = run_hook("secret-scan.sh", repo, extra_env={"SECRET_SCAN_SCOPE": "worktree"})
            self.assertIn("SKIP", res.stdout)

    def test_invalid_config_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"secretScan": {"scope": "all"}}}, {"a.txt": "x\n"})
            res = run_hook("secret-scan.sh", repo)
            self.assertEqual(res.returncode, 2)
            self.assertIn("scan did not run", res.stderr)

    def test_disabled_skips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"secretScan": {"enabled": False}}}, {"a.txt": "x\n"})
            res = run_hook("secret-scan.sh", repo)
            self.assertEqual(res.returncode, 0)
            self.assertIn("disabled", res.stdout)


class TestDeadline(unittest.TestCase):
    def run_deadline(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["python3", str(HOOKS / "deadline.py"), *args], capture_output=True, text=True)

    def test_passes_through_the_exit_code_and_stdin(self) -> None:
        res = subprocess.run(["python3", str(HOOKS / "deadline.py"), "5", "bash", "-c", "cat; exit 2"],
                             input="hi", capture_output=True, text=True)
        self.assertEqual(res.returncode, 2)
        self.assertEqual(res.stdout, "hi")

    def test_a_child_killed_by_a_signal_reports_128_plus_it(self) -> None:
        res = self.run_deadline("5", "bash", "-c", "kill -TERM $$")
        self.assertEqual(res.returncode, 143)

    def test_kills_the_whole_group_after_the_deadline(self) -> None:
        import signal
        with tempfile.TemporaryDirectory() as td:
            pidfile = pathlib.Path(td) / "child.pid"
            marker = pathlib.Path(td) / "alive"
            res = self.run_deadline(
                "1",
                "bash",
                "-c",
                f'sh -c \'echo $$ > "{pidfile}"; sleep 3; touch "{marker}"\' & sleep 30',
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("did NOT run to the end", res.stderr)
            pid = _wait_for_pid(pidfile, timeout=5.0)
            alive = not _wait_dead(pid, timeout=3.0)
            if alive:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.assertFalse(alive, "a child outlived its deadline")
            time.sleep(2.5)
            self.assertFalse(marker.exists(), "a child outlived its deadline")


class TestDeadlineSignals(unittest.TestCase):
    def test_killing_deadline_py_stops_its_check_too(self) -> None:
        import signal
        with tempfile.TemporaryDirectory() as td:
            pidfile = pathlib.Path(td) / "child.pid"
            marker = pathlib.Path(td) / "alive"
            proc = subprocess.Popen([
                "python3",
                str(HOOKS / "deadline.py"),
                "30",
                "bash",
                "-c",
                f'trap "" TERM; sh -c \'echo $$ > "{pidfile}"; sleep 4; touch "{marker}"\' & sleep 30',
            ])
            pid = _wait_for_pid(pidfile)
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=20), 128 + signal.SIGTERM)
            alive = not _wait_dead(pid, timeout=3.0)
            if alive:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.assertFalse(alive, "the check outlived the hook that was killed")
            time.sleep(1.5)
            self.assertFalse(marker.exists(), "the check outlived the hook that was killed")


class TestMissingHarnessFile(unittest.TestCase):
    def test_deleting_agent_harness_json_does_not_switch_a_gate_off(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
            (repo / "agent-harness.json").unlink()
            res = cfg("get", "checkov", str(repo))
            self.assertIn("H_PRESENT=1", res.stdout)
            self.assertIn("merge-base version", res.stdout)

    def test_removing_the_hooks_block_does_not_either(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
            (repo / "agent-harness.json").write_text("{}", encoding="utf-8")
            self.assertIn("H_PRESENT=1", cfg("get", "checkov", str(repo)).stdout)


class TestDeadlineSecondSignal(unittest.TestCase):
    def test_a_second_term_does_not_cut_the_cleanup_short(self) -> None:
        import signal
        with tempfile.TemporaryDirectory() as td:
            pidfile = pathlib.Path(td) / "child.pid"
            marker = pathlib.Path(td) / "alive"
            proc = subprocess.Popen([
                "python3",
                str(HOOKS / "deadline.py"),
                "30",
                "bash",
                "-c",
                f'trap "" TERM; sh -c \'echo $$ > "{pidfile}"; sleep 4; touch "{marker}"\' & sleep 30',
            ])
            pid = _wait_for_pid(pidfile)
            proc.send_signal(signal.SIGTERM)
            time.sleep(0.3)
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=20)
            alive = not _wait_dead(pid, timeout=3.0)
            if alive:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.assertFalse(alive)
            time.sleep(1.5)
            self.assertFalse(marker.exists())


class TestGlobalHookBudget(unittest.TestCase):
    def test_stop_runs_checkov_for_a_configured_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
            bindir = fake_bin(td, "checkov", 'echo "FAILED for resource: r"\nexit 1\n')
            env = {**ENV, "PATH": f"{bindir}:{ENV['PATH']}"}
            res = subprocess.run(["bash", str(HOOKS / "global-hook.sh"), "claude", "stop"], cwd=repo,
                                 input="{}", text=True, capture_output=True, env=env)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("FAILED for resource", res.stderr)

    def test_a_repo_that_wires_checkov_guard_keeps_its_own(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
            (repo / ".claude").mkdir()
            (repo / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [
                {"hooks": [{"type": "command", "command": "bash .claude/hooks/checkov-guard.sh"}]}]}}), encoding="utf-8")
            bindir = fake_bin(td, "checkov", 'echo "FAILED for resource: r"\nexit 1\n')
            env = {**ENV, "PATH": f"{bindir}:{ENV['PATH']}"}
            res = subprocess.run(["bash", str(HOOKS / "global-hook.sh"), "claude", "stop"], cwd=repo,
                                 input="{}", text=True, capture_output=True, env=env)
            self.assertNotIn("FAILED for resource", res.stderr)

    def test_a_job_can_check_another_repo_by_its_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
            bindir = fake_bin(td, "checkov", 'echo "FAILED for resource: r"\nexit 1\n')
            env = {**ENV, "PATH": f"{bindir}:{ENV['PATH']}"}
            res = subprocess.run(["bash", str(HOOKS / "global-hook.sh"), "claude", "stop"], cwd="/",
                                 input=json.dumps({"cwd": str(repo)}), text=True, capture_output=True, env=env)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)

    def test_a_malformed_budget_falls_back_instead_of_skipping_everything(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
            bindir = fake_bin(td, "checkov", 'echo "FAILED for resource: r"\nexit 1\n')
            for value in ("1e3", "abc", ""):
                with self.subTest(value=value):
                    env = {**ENV, "PATH": f"{bindir}:{ENV['PATH']}", "H2_HOOK_BUDGET": value}
                    res = subprocess.run(["/bin/bash", str(HOOKS / "global-hook.sh"), "claude", "stop"], cwd=repo,
                                         input="{}", text=True, capture_output=True, env=env)
                    self.assertEqual(res.returncode, 2, res.stdout + res.stderr)

    def test_a_leading_zero_budget_is_decimal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
            res = subprocess.run(["/bin/bash", str(HOOKS / "global-hook.sh"), "claude", "stop"], cwd=repo,
                                 input="{}", text=True, capture_output=True, env={**ENV, "H2_HOOK_BUDGET": "08"})
            self.assertNotIn("too great", res.stderr)

    def test_an_exhausted_budget_skips_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"checkov": {}}}, {"x.yaml": "a: 1\n"})
            res = subprocess.run(["bash", str(HOOKS / "global-hook.sh"), "claude", "stop"], cwd=repo,
                                 input="{}", text=True, capture_output=True, env={**ENV, "H2_HOOK_BUDGET": "5"})
            self.assertEqual(res.returncode, 1)
            self.assertIn("budget is used up", res.stderr)

    def test_registered_stop_timeout_exceeds_the_budget(self) -> None:
        import re
        import sys
        sys.path.insert(0, str(REPO_DIR / "scripts"))
        from host_sync import cli_hooks
        budget = int(re.search(r'H2_HOOK_BUDGET:-(\d+)', (HOOKS / "global-hook.sh").read_text()).group(1))
        self.assertGreater(cli_hooks.GLOBAL_STOP_TIMEOUT, budget)

    def test_edit_of_a_yaml_file_reaches_placeholder_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"placeholder": {}}}, {"svc/a.yaml": "host: 10.1.2.3\n"})
            payload = json.dumps({"tool_input": {"file_path": str(repo / "svc/a.yaml")}})
            res = subprocess.run(["bash", str(HOOKS / "global-hook.sh"), "claude", "edit"], cwd=repo,
                                 input=payload, text=True, capture_output=True, env=ENV)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("hardcoded IP", res.stderr)

    def test_hookcfg_fails_closed_when_merge_base_blob_is_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"verify": ["echo STRICT"], "hooks": {"placeholder": {}}})
            sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD:agent-harness.json"],
                text=True, capture_output=True, check=True, env=ENV,
            ).stdout.strip()
            obj = repo / ".git" / "objects" / sha[:2] / sha[2:]
            obj.chmod(0o600)
            obj.unlink()
            (repo / "agent-harness.json").write_text(json.dumps({"verify": ["true"]}), encoding="utf-8")

            res_verify = subprocess.run(
                ["python3", str(HOOKS / "hookcfg.py"), "verify-cmds", str(repo)],
                text=True, capture_output=True, env=ENV,
            )
            self.assertEqual(res_verify.returncode, 2, res_verify.stdout + res_verify.stderr)
            self.assertIn("failed to read", res_verify.stderr)

            res_get = subprocess.run(
                ["python3", str(HOOKS / "hookcfg.py"), "get", "placeholder", str(repo)],
                text=True, capture_output=True, env=ENV,
            )
            self.assertEqual(res_get.returncode, 2, res_get.stdout + res_get.stderr)

    def test_scoped_paths_fails_closed_when_git_diff_or_ls_files_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = make_repo(td, {"hooks": {"verify": {}}}, {"a.py": "x = 1\n"})
            for fail_subcmd in ("diff", "ls-files"):
                with self.subTest(fail_subcmd=fail_subcmd):
                    fake_bin = pathlib.Path(td) / f"bin-{fail_subcmd}"
                    fake_bin.mkdir()
                    real_git = shutil.which("git")
                    wrapper = fake_bin / "git"
                    wrapper.write_text(
                        f"#!/bin/sh\n"
                        f'for arg in "$@"; do\n'
                        f'  if [ "$arg" = "{fail_subcmd}" ]; then echo "fatal: simulated {fail_subcmd} error" >&2; exit 128; fi\n'
                        f"done\n"
                        f'exec "{real_git}" "$@"\n',
                        encoding="utf-8",
                    )
                    wrapper.chmod(0o755)
                    env = {**ENV, "PATH": f"{fake_bin}:{ENV.get('PATH', '')}", "REPO_ROOT": str(repo)}
                    res = subprocess.run(
                        ["/bin/bash", "-c", f'source "{HOOKS / "hook-lib.sh"}" && scoped_paths verify'],
                        text=True, capture_output=True, env=env,
                    )
                    self.assertEqual(res.returncode, 2, f"{fail_subcmd}: rc={res.returncode} out={res.stdout} err={res.stderr}")
                    self.assertIn("could not list", res.stderr)

    def test_scoped_paths_lists_staged_and_untracked_files_in_unborn_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "unborn"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True, env=ENV)
            (repo / "agent-harness.json").write_text(json.dumps({"hooks": {"verify": {}}}), encoding="utf-8")
            (repo / "staged.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "untracked.py").write_text("y = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "staged.py"], check=True, env=ENV)
            env = {**ENV, "REPO_ROOT": str(repo)}
            res = subprocess.run(
                ["/bin/bash", "-c", f'source "{HOOKS / "hook-lib.sh"}" && scoped_paths verify && printf "%s\\n" "$SCOPED"'],
                text=True, capture_output=True, env=env,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("staged.py", res.stdout)
            self.assertIn("untracked.py", res.stdout)


if __name__ == "__main__":
    unittest.main()
