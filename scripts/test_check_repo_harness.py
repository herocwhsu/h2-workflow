#!/usr/bin/env python3
"""Tests for scripts/check-repo-harness.py."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import unittest
import unittest.mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CHECKER = REPO_ROOT / "scripts" / "check-repo-harness.py"


def _repo(parent: pathlib.Path, name: str, files: dict[str, str]) -> pathlib.Path:
    repo = parent / name
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for rel, text in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    return repo


def _check(*repos: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python3", str(CHECKER), *map(str, repos)], text=True, capture_output=True,
        env={**os.environ, "NO_COLOR": "1"},
    )


GOOD = json.dumps({
    "schema_version": 1,
    "stack": ["python"],
    "skills": ["cve-audit"],
    "semgrep": {"rulesets": ["p/python"]},
    "verify": ["true"],
})


class TestCheckRepoHarness(unittest.TestCase):
    def test_clean_repo_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repo(pathlib.Path(td), "good", {"agent-harness.json": GOOD})
            res = _check(repo)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("good: ok", res.stdout)

    def test_missing_harness_is_info_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repo(pathlib.Path(td), "bare", {"README.md": "hi\n"})
            res = _check(repo)
            self.assertEqual(res.returncode, 0, res.stdout)
            self.assertIn("no agent-harness.json", res.stdout)

    def test_legacy_schema_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            legacy = json.dumps({"harness": {"source": "agent-skills-setup"}, "hooks": [], "skill_packs": ["x"]})
            repo = _repo(pathlib.Path(td), "old", {"agent-harness.json": legacy})
            res = _check(repo)
            self.assertEqual(res.returncode, 1)
            for key in ("harness", "hooks", "skill_packs"):
                self.assertIn(f"legacy key '{key}'", res.stdout)

    def test_invalid_json_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repo(pathlib.Path(td), "broken", {"agent-harness.json": "{"})
            res = _check(repo)
            self.assertEqual(res.returncode, 1)
            self.assertIn("invalid JSON", res.stdout)

    def test_unknown_skill_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = json.dumps({"skills": ["no-such-skill"]})
            repo = _repo(pathlib.Path(td), "sk", {"agent-harness.json": cfg})
            res = _check(repo)
            self.assertEqual(res.returncode, 1)
            self.assertIn("unknown skill 'no-such-skill'", res.stdout)

    def test_semgrep_block_rejected_by_runner_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = json.dumps({"stack": ["python"], "semgrep": {"args": ["--autofix"]}})
            repo = _repo(pathlib.Path(td), "sg", {"agent-harness.json": cfg, "app.py": "x = 1\n"})
            res = _check(repo)
            self.assertEqual(res.returncode, 1)
            self.assertIn("semgrep", res.stdout)
            self.assertIn("invalid args", res.stdout)

    def test_hooks_block_rejected_by_hookcfg_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = json.dumps({"hooks": {"verify": {"deadline": "soon"}}})
            repo = _repo(pathlib.Path(td), "hk", {"agent-harness.json": cfg})
            res = _check(repo)
            self.assertEqual(res.returncode, 1)
            self.assertIn("hooks block rejected", res.stdout)
            self.assertIn("deadline", res.stdout)

    def test_valid_hooks_block_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = json.dumps({"hooks": {"verify": {"deadline": 90}, "checkov": {"dir": "."}}})
            repo = _repo(pathlib.Path(td), "hk2", {"agent-harness.json": cfg})
            res = _check(repo)
            self.assertNotIn("hooks", res.stdout)
            self.assertEqual(res.returncode, 0, res.stdout)

    def test_hooks_as_a_list_is_still_the_legacy_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repo(pathlib.Path(td), "hk3", {"agent-harness.json": json.dumps({"hooks": ["x"]})})
            res = _check(repo)
            self.assertEqual(res.returncode, 1)
            self.assertIn("legacy key 'hooks'", res.stdout)

    def test_retired_path_in_active_file_fails_but_history_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repo(pathlib.Path(td), "refs", {
                "agent-harness.json": GOOD,
                "AGENTS.md": "run ~/.agent-skills-setup/outside-agent.sh\n",
                "scripts/x.py": "P = '~/Project/pi-workflow/catalog.json'\n",
                "PROGRESS.md": "used ~/.agent-skills-setup/outside-agent.sh\n",
                "docs/archive/old.md": "see ~/Project/pi-workflow/README.md\n",
            })
            res = _check(repo)
            self.assertEqual(res.returncode, 1)
            self.assertIn("AGENTS.md:1", res.stdout)
            self.assertIn("scripts/x.py:1", res.stdout)
            self.assertNotIn("PROGRESS.md", res.stdout)
            self.assertNotIn("docs/archive", res.stdout)

    def test_default_scans_sibling_git_repos_but_not_itself(self) -> None:
        res = subprocess.run(["python3", str(CHECKER), "--list"], text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        listed = [pathlib.Path(p) for p in res.stdout.split()]
        self.assertNotIn(REPO_ROOT, listed)
        self.assertTrue(all(p.parent == REPO_ROOT.parent for p in listed))


    def test_default_scan_skips_excluded_repos_but_an_explicit_path_still_checks_them(self) -> None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("check_repo_harness", CHECKER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td).resolve()
            keep = _repo(base, "keep-me", {})
            skip = _repo(base, "we-skills", {})
            fake_root = _repo(base, "h2-workflow", {})
            with unittest.mock.patch.object(mod, "H2_ROOT", fake_root):
                self.assertEqual(mod.sibling_repos(), [keep])
            self.assertEqual(_check(skip).returncode, 0)


class TestCheckRepoHarnessEdges(unittest.TestCase):
    def test_missing_or_non_git_path_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plain = pathlib.Path(td) / "plain"
            plain.mkdir()
            (plain / "AGENTS.md").write_text("~/.agent-skills-setup/x\n", encoding="utf-8")
            for target in (pathlib.Path(td) / "nope", plain):
                res = _check(target)
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertIn("not a git repo", res.stdout)

    def test_history_file_with_non_ascii_name_or_grep_color_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repo(pathlib.Path(td), "hist", {
                "agent-harness.json": GOOD,
                "docs/archive/\u7b46\u8a18.md": "~/.agent-skills-setup/old.sh\n",
                "docs/archive/old.md": "~/.agent-skills-setup/foo\n",
            })
            subprocess.run(["git", "-C", str(repo), "config", "color.grep", "always"], check=True)
            res = _check(repo)
            self.assertEqual(res.returncode, 0, res.stdout)

    def test_colon_in_filename_is_reported_intact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repo(pathlib.Path(td), "colon", {"agent-harness.json": GOOD, "notes:2026.md": "~/.agent-skills-setup/x\n"})
            res = _check(repo)
            self.assertEqual(res.returncode, 1)
            self.assertIn("notes:2026.md:1: retired path", res.stdout)

    def test_skill_outside_work_dir_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for i, bad in enumerate(["../common/agent-native", str(REPO_ROOT / "skills/common/agent-native")]):
                repo = _repo(pathlib.Path(td), f"trav{i}", {"agent-harness.json": json.dumps({"skills": [bad]})})
                res = _check(repo)
                self.assertEqual(res.returncode, 1, res.stdout)
                self.assertIn("unknown skill", res.stdout)

    def test_non_object_semgrep_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _repo(pathlib.Path(td), "badsg", {"agent-harness.json": json.dumps({"semgrep": ["p/python"]})})
            res = _check(repo)
            self.assertEqual(res.returncode, 1, res.stdout)
            self.assertIn("semgrep must be an object", res.stdout)


if __name__ == "__main__":
    unittest.main()
