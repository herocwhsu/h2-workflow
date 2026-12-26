#!/usr/bin/env python3
"""Tests for hooks/semgrep-runner.sh stack isolation and repo-local overrides."""

from __future__ import annotations

import concurrent.futures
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


    def test_include_limits_changed_files_to_matching_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {
                "stack": [],
                "semgrep": {
                    "rulesets": ["p/kubernetes"],
                    "include": ["services/**/*.yaml", "cluster/**/*.yml", "**/*.sh"],
                },
            })
            for rel in ["services/a/deploy.yaml", "services/b.yaml", "cluster/x/y/z.yml", "docs/conf.yaml",
                        "run.sh", "tools/deep/x.sh", "README2.md"]:
                f = repo / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("a: 1\n", encoding="utf-8")
            res = _dry_run(repo)
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertEqual(out["targets"], ["cluster/x/y/z.yml", "run.sh", "services/a/deploy.yaml", "services/b.yaml", "tools/deep/x.sh"])

    def test_include_and_exclude_use_gitignore_rules_like_semgrep(self) -> None:
        files = ["run.sh", "deep/d/z.sh", "services/b.yaml", "services/a/c.yml", "services/vendor/v.yaml", "docs/x.yaml"]
        cases = [
            ({"include": ["*.sh"]}, ["deep/d/z.sh", "run.sh"]),
            ({"include": ["services"]}, ["services/a/c.yml", "services/b.yaml", "services/vendor/v.yaml"]),
            ({"include": ["services/"], "exclude": ["vendor"]}, ["services/a/c.yml", "services/b.yaml"]),
            ({"include": ["services/*"]}, ["services/a/c.yml", "services/b.yaml", "services/vendor/v.yaml"]),
            ({"exclude": ["services/**", "*.sh"]}, ["docs/x.yaml"]),
            ({"include": ["services/*/"]}, ["services/a/c.yml", "services/vendor/v.yaml"]),
            ({"include": ["run.sh/"]}, []),
            ({"exclude": ["*/"]}, ["run.sh"]),
        ]
        for semgrep, want in cases:
            with tempfile.TemporaryDirectory() as td:
                repo = _init_pushed_repo(pathlib.Path(td), {"stack": [], "semgrep": {"rulesets": ["p/x"], **semgrep}})
                for rel in files:
                    f = repo / rel
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text("a: 1\n", encoding="utf-8")
                res = _dry_run(repo)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(json.loads(res.stdout)["targets"] if want else [], want, (semgrep, res.stdout))

    def test_include_applies_to_full_scans(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {"stack": ["python"], "semgrep": {"include": ["src/**", "lib"]}})
            res = subprocess.run(["bash", str(RUNNER), "--dry-run", "--all", str(repo)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            cmd = json.loads(res.stdout)["cmd"]
            self.assertEqual([cmd[i + 1] for i, a in enumerate(cmd) if a == "--include"], ["src/**", "lib"])

    def test_patterns_outside_the_shared_glob_subset_fail_loudly(self) -> None:
        bad_values = [
            ["/etc/**"], ["../x/**"], "src/**", ["!app.py"], ["src/\u0000x.py"], ["src/**\n*"], ["-x"],
            ["a**b.py"], ["src/[ah]it.py"], ["./src/**"], ["   "], ["src//x"], ["x" * 300], ["#x.py"],
        ]
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            for key in ("include", "exclude"):
                for bad in bad_values:
                    (repo / "agent-harness.json").write_text(
                        json.dumps({"stack": ["python"], "semgrep": {key: bad}}), encoding="utf-8")
                    res = _dry_run(repo)
                    self.assertEqual(res.returncode, 2, (key, bad, res.stdout, res.stderr))

    def test_matching_stays_fast_on_deep_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_pushed_repo(pathlib.Path(td), {"stack": ["python"], "semgrep": {
                "include": ["**/a/" * 30 + "b", "*a" * 60 + "*b", "**/x.py"],
            }})
            f = repo / ("a/" * 40) / ("a" * 200 + ".py")
            f.parent.mkdir(parents=True)
            f.write_text("x = 1\n", encoding="utf-8")
            res = subprocess.run(["bash", str(RUNNER), "--dry-run", str(repo)], text=True, capture_output=True, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_file_under_a_symlinked_directory_is_not_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as outside:
            repo = _init_pushed_repo(pathlib.Path(td), {"stack": ["python"], "semgrep": {}})
            (pathlib.Path(outside) / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "src/app.py")
            _git(repo, "commit", "-q", "-m", "src")
            shutil.rmtree(repo / "src")
            (repo / "src").symlink_to(outside)
            res = _dry_run(repo)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("SKIP", res.stdout)

@unittest.skipUnless(shutil.which("semgrep"), "semgrep not installed")
class TestSemgrepRunnerLive(unittest.TestCase):
    def test_include_and_exclude_select_what_semgrep_selects(self) -> None:
        files = ["run.sh", "deep/d/z.sh", "services/b.yaml", "services/a/c.yml", "src/x.py/y.py", "src/d.py", "foo.sh"]
        cases = [("include", "services/*/"), ("include", "src/**/"), ("include", "*.sh"), ("exclude", "*/"),
                 ("exclude", "foo.sh/"), ("include", "**/src"), ("exclude", "services")]
        with tempfile.TemporaryDirectory() as rd:
            rule = pathlib.Path(rd) / "r.yml"
            rule.write_text("rules:\n- id: none\n  pattern-regex: zz-never\n  message: m\n  languages: [generic]\n  severity: ERROR\n")

            def compare(case: tuple[str, str]) -> tuple[set, set]:
                key, pat = case
                with tempfile.TemporaryDirectory() as td:
                    repo = _init_pushed_repo(pathlib.Path(td), {"stack": [], "semgrep": {"rulesets": ["p/x"], key: [pat]}})
                    for rel in files:
                        f = repo / rel
                        f.parent.mkdir(parents=True, exist_ok=True)
                        f.write_text("a\n", encoding="utf-8")
                    res = _dry_run(repo)
                    mine = set(json.loads(res.stdout)["targets"]) if res.stdout.startswith("{") else set()
                    ls = subprocess.run(["semgrep", "scan", "--x-ls", "--config", str(rule), f"--{key}", pat, "--", "."],
                                        cwd=repo, text=True, capture_output=True)
                    return mine, {line.strip().removeprefix("./") for line in ls.stdout.splitlines()} & set(files)

            # Each semgrep start costs seconds; run the cases side by side.
            with concurrent.futures.ThreadPoolExecutor(len(cases)) as pool:
                for case, (mine, theirs) in zip(cases, pool.map(compare, cases)):
                    self.assertEqual(mine, theirs, case)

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

    def test_uses_merge_base_harness_when_deleted_or_disabled_in_working_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, {})
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "agent-harness.json").unlink()
            res_del = _dry_run(repo)
            self.assertEqual(res_del.returncode, 0, res_del.stderr)
            self.assertEqual(json.loads(res_del.stdout)["targets"], ["app.py"])

            (repo / "agent-harness.json").write_text(
                json.dumps({"stack": ["python"], "semgrep": {"enabled": False}}),
                encoding="utf-8",
            )
            res_dis = _dry_run(repo)
            self.assertEqual(res_dis.returncode, 0, res_dis.stderr)
            self.assertEqual(json.loads(res_dis.stdout)["targets"], ["app.py"])

    def test_symlink_harness_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, {})
            outside = pathlib.Path(td) / "outside.json"
            outside.write_text(json.dumps({"stack": ["python"], "semgrep": {}}), encoding="utf-8")
            (repo / "agent-harness.json").unlink()
            (repo / "agent-harness.json").symlink_to(outside)
            res = _dry_run(repo)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("symlink", res.stderr)

            _git(repo, "add", "agent-harness.json")
            _git(repo, "commit", "-q", "-m", "symlink")
            _git(repo, "push", "-q")
            res_base = _dry_run(repo)
            self.assertEqual(res_base.returncode, 2, res_base.stdout + res_base.stderr)
            self.assertIn("symlink", res_base.stderr)

    def test_unreadable_merge_base_blob_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, {})
            sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD:agent-harness.json"],
                text=True,
                capture_output=True,
                check=True,
            ).stdout.strip()
            obj = repo / ".git" / "objects" / sha[:2] / sha[2:]
            obj.chmod(0o600)
            obj.unlink()
            # Delete working copy so fail-open would print SKIP and exit 0
            (repo / "agent-harness.json").unlink()
            res = _dry_run(repo)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("failed to read", res.stderr)

    def test_hookcfg_base_failure_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._repo(td, {})
            # Point python3 to a wrapper that fails `hookcfg.py base` so `|| true` would fail open
            fake_bin = pathlib.Path(td) / "bin"
            fake_bin.mkdir()
            real_py = shutil.which("python3")
            wrapper = fake_bin / "python3"
            wrapper.write_text(
                f"#!/usr/bin/env bash\n"
                f'if [[ "$*" == *"hookcfg.py base"* ]]; then exit 9; fi\n'
                f'exec "{real_py}" "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
            res = subprocess.run(
                ["bash", str(RUNNER), "--dry-run", str(repo)],
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("merge-base", res.stderr)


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
