#!/usr/bin/env python3
"""Tests for hooks/semgrep-runner.sh stack isolation and repo-local overrides."""

from __future__ import annotations

import json
import os
import shutil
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


def _git(repo: pathlib.Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True)


def _init_pushed_repo(tmp: pathlib.Path, harness: dict) -> pathlib.Path:
    origin = tmp / "origin.git"
    work = tmp / "repo"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    (work / "agent-harness.json").write_text(json.dumps(harness), encoding="utf-8")
    _git(work, "add", "agent-harness.json")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "push", "-q", "-u", "origin", "HEAD")
    return work


def _dry_run(repo: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(RUNNER), "--dry-run", str(repo)], text=True, capture_output=True)


SHELL_TRUE = "import subprocess\nsubprocess.run('ls', shell=True)\n"


class TestSemgrepRunnerScope(unittest.TestCase):
    def test_rulesets_become_registry_configs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {
                "stack": ["python"],
                "semgrep": {"rulesets": ["p/python", "p/owasp-top-ten"]},
            })
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            res = _dry_run(repo)
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertIn("p/python", out["configs"])
            self.assertIn("p/owasp-top-ten", out["configs"])
            self.assertTrue(any(c.endswith("templates/semgrep/python.yml") for c in out["configs"]))

    def test_invalid_ruleset_fails_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {
                "stack": ["python"],
                "semgrep": {"rulesets": ["--dangerous-flag"]},
            })
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            res = _dry_run(repo)
            self.assertEqual(res.returncode, 2)
            self.assertIn("invalid ruleset", res.stderr)

    def test_unpushed_commit_is_in_scope_with_merge_base_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {"stack": ["python"], "semgrep": {}})
            base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True).stdout.strip()
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-q", "-m", "ahead")
            res = _dry_run(repo)
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertEqual(out["targets"], ["app.py"])
            self.assertEqual(out["baseline"], base)
            i = out["cmd"].index("--baseline-commit")
            self.assertEqual(out["cmd"][i + 1], base)

    def test_shell_and_yaml_stacks_need_no_template(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {
                "stack": ["python", "shell", "yaml"],
                "semgrep": {"rulesets": ["p/secrets"]},
            })
            (repo / "run.sh").write_text("echo hi\n", encoding="utf-8")
            (repo / "conf.yaml").write_text("a: 1\n", encoding="utf-8")
            (repo / "notes.md").write_text("hi\n", encoding="utf-8")
            res = _dry_run(repo)
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertEqual(out["targets"], ["conf.yaml", "run.sh"])
            self.assertFalse(any("shell.yml" in c or "yaml.yml" in c for c in out["configs"]))


@unittest.skipUnless(shutil.which("semgrep"), "semgrep not installed")
class TestSemgrepRunnerLive(unittest.TestCase):
    def test_new_finding_blocks_with_detail_on_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {"stack": ["python"], "semgrep": {}})
            (repo / "app.py").write_text(SHELL_TRUE, encoding="utf-8")
            res = subprocess.run(["bash", str(RUNNER), str(repo)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("h2-python-subprocess-shell-true", res.stderr)
            self.assertNotIn("h2-python-subprocess-shell-true", res.stdout)

    def test_pushed_finding_in_touched_file_does_not_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {"stack": ["python"], "semgrep": {}})
            (repo / "app.py").write_text(SHELL_TRUE, encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-q", "-m", "legacy")
            _git(repo, "push", "-q")
            (repo / "app.py").write_text(SHELL_TRUE + "y = 2\n", encoding="utf-8")
            res = subprocess.run(["bash", str(RUNNER), str(repo)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


class TestSemgrepRunnerHardening(unittest.TestCase):
    def _repo(self, td: str, semgrep: dict, stack=("python",)) -> pathlib.Path:
        return _init_pushed_repo(pathlib.Path(td), {"stack": list(stack), "semgrep": semgrep})

    def _rejects(self, semgrep: dict, needle: str) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, semgrep)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            res = _dry_run(repo)
            self.assertEqual(res.returncode, 2, res.stdout)
            self.assertIn(needle, res.stderr)

    def test_output_and_autofix_args_rejected(self) -> None:
        self._rejects({"args": ["--text-output", "/tmp/x"]}, "invalid args")
        self._rejects({"args": ["--autofix"]}, "invalid args")
        self._rejects({"args": ["--severity"]}, "invalid args")

    def test_extra_config_outside_repo_rejected(self) -> None:
        self._rejects({"extraConfig": "/etc/hosts"}, "extraConfig")
        self._rejects({"extraConfig": "../outside.yml"}, "extraConfig")

    def test_extends_path_rejected(self) -> None:
        self._rejects({"extends": ["../../tmp/evil"]}, "unknown template")

    def test_ruleset_dot_segments_rejected(self) -> None:
        self._rejects({"rulesets": ["p/../../evil"]}, "invalid ruleset")

    def test_non_list_fields_rejected(self) -> None:
        self._rejects({"rulesets": "p/python"}, "must be a list")
        self._rejects({"args": 123}, "must be a list")

    def test_explicit_empty_extends_loads_no_template(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, {"extends": [], "rulesets": ["p/python"]})
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            out = json.loads(_dry_run(repo).stdout)
            self.assertEqual(out["configs"], ["p/python"])

    def test_targets_follow_double_dash_and_skip_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, {})
            (repo / "-bad.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "link.py").symlink_to(repo / "-bad.py")
            out = json.loads(_dry_run(repo).stdout)
            self.assertEqual(out["targets"], ["-bad.py"])
            self.assertEqual(out["cmd"][-2:], ["--", "-bad.py"])

    def test_non_ascii_filename_in_scope(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, {})
            (repo / "caf\u00e9.py").write_text("x = 1\n", encoding="utf-8")
            out = json.loads(_dry_run(repo).stdout)
            self.assertEqual(out["targets"], ["caf\u00e9.py"])

    def test_staged_file_in_unborn_repo_in_scope(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "agent-harness.json").write_text(json.dumps({"stack": ["python"], "semgrep": {}}), encoding="utf-8")
            (repo / "bad.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "bad.py")
            out = json.loads(_dry_run(repo).stdout)
            self.assertIn("bad.py", out["targets"])

    def test_branch_without_upstream_uses_origin_head(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, {})
            _git(repo, "remote", "set-head", "origin", "--auto")
            base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True).stdout.strip()
            _git(repo, "checkout", "-q", "-b", "feature")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-q", "-m", "feature work")
            out = json.loads(_dry_run(repo).stdout)
            self.assertEqual(out["baseline"], base)
            self.assertEqual(out["targets"], ["app.py"])


@unittest.skipUnless(shutil.which("semgrep"), "semgrep not installed")
class TestSemgrepRunnerToolErrors(unittest.TestCase):
    def test_semgrep_error_is_loud_but_not_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {"stack": ["python"], "semgrep": {"extraConfig": "broken.yml"}})
            (repo / "broken.yml").write_text("rules: [ {id: x\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            res = subprocess.run(["bash", str(RUNNER), str(repo)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn("semgrep failed", res.stderr)


if __name__ == "__main__":
    unittest.main()
