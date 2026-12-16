#!/usr/bin/env python3
"""Permission matrix for outside_agent.build_argv: what each purpose may do, per runner."""

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT_PATH = pathlib.Path(__file__).with_name("outside_agent.py")

WRITE_CAPABLE_FLAGS = ("--dangerously-skip-permissions", "danger-full-access", "acceptEdits", "workspace-write", "accept-edits")
READ_ONLY_RUNNERS = ("kiro-cli:claude", "kiro-cli:gpt", "kiro-gw:claude", "kiro-gw:gpt", "direct:claude", "direct:gpt", "agy:gemini")


def load_module():
    spec = importlib.util.spec_from_file_location("outside_agent", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["outside_agent"] = mod
    spec.loader.exec_module(mod)
    return mod


def flat(argv):
    return " ".join(argv)


class TestNonWritingPurposesAreReadOnly(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.mod.load_models()

    def test_review_and_unedited_delegate_never_carry_write_capable_flags(self):
        for name in READ_ONLY_RUNNERS:
            for purpose, allow_edits in (("review", False), ("delegate", False)):
                argv = self.mod.build_argv(name, "p", purpose, allow_edits)
                text = flat(argv)
                for bad in WRITE_CAPABLE_FLAGS:
                    self.assertNotIn(bad, text, f"{name} {purpose}: {bad}")
                self.assertNotIn("fs_write", text, f"{name} {purpose}")
                self.assertNotIn("execute_bash", text, f"{name} {purpose}")

    def test_kiro_gw_claude_overrides_a_bypass_default_mode_for_review(self):
        for purpose in ("review", "delegate"):
            text = flat(self.mod.build_argv("kiro-gw:claude", "p", purpose, False))
            self.assertIn("--permission-mode default", text, "a user's defaultMode: bypassPermissions must not apply")

    def test_unedited_delegate_uses_the_review_allowlist_not_any_bash(self):
        text = flat(self.mod.build_argv("kiro-gw:claude", "p", "delegate", False))
        self.assertNotIn("Bash,Read", text)
        self.assertIn("Bash(git status *)", text)

    def test_agy_review_replaces_the_global_allowlist_and_runs_in_plan_mode(self):
        for purpose in ("review", "delegate"):
            argv = self.mod.build_argv("agy:gemini", "p", purpose, False)
            self.assertIn("--mode", argv)
            self.assertEqual(argv[argv.index("--mode") + 1], "plan")
            self.assertIn("--settings", argv)
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertEqual(settings["permissions"]["allow"], list(self.mod.AGY_REVIEW_ALLOW))
            self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_agy_review_is_refused_outside_a_trusted_workspace(self):
        why = self.mod.precheck("agy:gemini", {}, purpose="review", cwd="/private/var/folders/x/T/untrusted")
        self.assertIn("trustedWorkspaces", why or "")
        self.assertIsNone(self.mod.precheck("agy:gemini", {}, purpose="investigate", cwd="/private/var/folders/x/T/untrusted"))

    def test_edits_still_get_write_capable_flags_when_asked(self):
        self.assertIn("--dangerously-skip-permissions", self.mod.build_argv("kiro-gw:claude", "p", "delegate", True)[-1])
        self.assertIn("fs_write", flat(self.mod.build_argv("kiro-cli:claude", "p", "delegate", True)))
        self.assertIn("workspace-write", flat(self.mod.build_argv("kiro-gw:gpt", "p", "delegate", True)))


class TestPiSubagentDefinitions(unittest.TestCase):
    AGENTS = SCRIPT_PATH.parent.parent / "agents"

    @staticmethod
    def front(path):
        head = path.read_text(encoding="utf-8").split("---", 2)[1]
        return dict(line.split(":", 1) for line in head.strip().splitlines() if ":" in line)

    def test_only_agents_that_may_edit_can_use_bash_without_the_repo_sandbox(self):
        for f in sorted(self.AGENTS.glob("*.md")):
            meta = {k.strip(): v.strip() for k, v in self.front(f).items()}
            tools = {t.strip() for t in meta.get("tools", "").split(",")}
            if "bash" in tools and not tools & {"edit", "write"}:
                self.assertEqual(meta.get("sandbox"), "readonly-repo", f"{f.name} has bash but can write to the repo")

    def test_agents_that_edit_declare_no_sandbox(self):
        meta = {k.strip(): v.strip() for k, v in self.front(self.AGENTS / "tdd-worker.md").items()}
        self.assertNotIn("sandbox", meta)

    def test_planner_stays_free_of_bash(self):
        meta = {k.strip(): v.strip() for k, v in self.front(self.AGENTS / "planner.md").items()}
        self.assertNotIn("bash", meta["tools"])


if __name__ == "__main__":
    unittest.main()
