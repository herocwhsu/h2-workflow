#!/usr/bin/env python3
"""Permission matrix for outside_agent.build_argv: what each purpose may do, per runner."""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from outside_agents import argv as oa_argv  # noqa: E402
from outside_agents import catalog as oa_catalog  # noqa: E402
from outside_agents import runner as oa_runner  # noqa: E402

SCRIPT_PATH = pathlib.Path(__file__).with_name("outside_agent.py")

WRITE_CAPABLE_FLAGS = ("--dangerously-skip-permissions", "danger-full-access", "acceptEdits", "workspace-write", "accept-edits")
READ_ONLY_RUNNERS = ("kiro-cli:claude", "kiro-cli:gpt", "kiro-gw:claude", "kiro-gw:gpt", "direct:claude", "direct:gpt", "agy:gemini")


def flat(argv):
    return " ".join(argv)


class TestNonWritingPurposesAreReadOnly(unittest.TestCase):
    def setUp(self):
        oa_catalog.load_models()

    def test_review_and_unedited_delegate_never_carry_write_capable_flags(self):
        for name in READ_ONLY_RUNNERS:
            for purpose, allow_edits in (("review", False), ("delegate", False)):
                argv = oa_argv.build_argv(name, "p", purpose, allow_edits)
                text = flat(argv)
                for bad in WRITE_CAPABLE_FLAGS:
                    self.assertNotIn(bad, text, f"{name} {purpose}: {bad}")
                self.assertNotIn("fs_write", text, f"{name} {purpose}")
                self.assertNotIn("execute_bash", text, f"{name} {purpose}")

    def test_kiro_gw_claude_overrides_a_bypass_default_mode_for_review(self):
        for purpose in ("review", "delegate"):
            text = flat(oa_argv.build_argv("kiro-gw:claude", "p", purpose, False))
            self.assertIn("--permission-mode default", text, "a user's defaultMode: bypassPermissions must not apply")

    def test_unedited_delegate_uses_the_review_allowlist_not_any_bash(self):
        text = flat(oa_argv.build_argv("kiro-gw:claude", "p", "delegate", False))
        self.assertNotIn("Bash,Read", text)
        self.assertIn("Bash(git status *)", text)

    def test_agy_review_replaces_the_global_allowlist_and_runs_in_plan_mode(self):
        for purpose in ("review", "delegate"):
            argv = oa_argv.build_argv("agy:gemini", "p", purpose, False)
            self.assertIn("--mode", argv)
            self.assertEqual(argv[argv.index("--mode") + 1], "plan")
            self.assertIn("--settings", argv)
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertEqual(settings["permissions"]["allow"], list(oa_argv.AGY_REVIEW_ALLOW))
            self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_agy_review_is_refused_outside_a_trusted_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            agy_bin = pathlib.Path(tmp) / "agy"
            agy_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            agy_bin.chmod(0o755)
            env = {"PATH": tmp, "HOME": tmp, "PI_CODING_AGENT_DIR": tmp}
            with mock.patch.dict(os.environ, {"HOME": tmp, "PI_CODING_AGENT_DIR": tmp}):
                why = oa_runner.precheck("agy:gemini", env, purpose="review", cwd="/private/var/folders/x/T/untrusted")
                self.assertIn("trustedWorkspaces", why or "")
                self.assertIsNone(oa_runner.precheck("agy:gemini", env, purpose="investigate", cwd="/private/var/folders/x/T/untrusted"))

    def test_edits_still_get_write_capable_flags_when_asked(self):
        self.assertIn("--dangerously-skip-permissions", oa_argv.build_argv("kiro-gw:claude", "p", "delegate", True)[-1])
        self.assertIn("fs_write", flat(oa_argv.build_argv("kiro-cli:claude", "p", "delegate", True)))
        self.assertIn("workspace-write", flat(oa_argv.build_argv("kiro-gw:gpt", "p", "delegate", True)))


class TestInstalledCliFlags(unittest.TestCase):
    """For each outside-agent CLI found on this host, its --help must still list every flag build_argv passes.

    Hosts without a CLI skip that CLI; run this after upgrading CLIs (update-all.sh --clis does).
    """

    HELP = {
        "claude": ["claude", "--help"],
        "codex": ["codex", "exec", "--help"],
        "agy": ["agy", "--help"],
        "kiro-cli": ["kiro-cli", "chat", "--help"],
    }

    @classmethod
    def setUpClass(cls):
        oa_catalog.load_models()
        cls.flags = {b: set() for b in cls.HELP}
        for name, kind in oa_catalog.KINDS.items():
            for purpose, edits, ex in (
                ("review", False, False), ("review", False, True), ("delegate", False, False),
                ("delegate", True, False), ("investigate", False, False),
            ):
                try:
                    argv = oa_argv.build_argv(name, "p", purpose, edits, allow_exec=ex)
                except ValueError:
                    continue
                if argv[0] in cls.flags:
                    cls.flags[argv[0]] |= {a.split("=")[0] for a in argv if a.startswith("--")}

    def test_every_installed_cli_still_accepts_the_flags_we_pass(self):
        for binary, cmd in self.HELP.items():
            with self.subTest(cli=binary):
                if not shutil.which(binary):
                    self.skipTest(f"{binary} is not installed on this host")
                r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
                text = r.stdout + r.stderr
                missing = sorted(f for f in self.flags[binary] if f not in text)
                self.assertEqual(missing, [], f"`{' '.join(cmd)}` no longer lists {missing}")


class TestPiSubagentDefinitions(unittest.TestCase):
    AGENTS = SCRIPT_PATH.parent.parent / "agents"

    @staticmethod
    def meta(path):
        head = path.read_text(encoding="utf-8").split("---", 2)[1]
        data = dict(line.split(":", 1) for line in head.splitlines() if ":" in line)
        data = {k.strip(): v.strip() for k, v in data.items()}
        data["tools"] = {x.strip() for x in data.get("tools", "").split(",") if x.strip()}
        return data

    def test_the_agent_files_are_found_and_parsed(self):
        names = {self.meta(f)["name"] for f in self.AGENTS.glob("*.md")}
        self.assertEqual(names, {"planner", "scout", "reviewer-spec", "reviewer-edge", "tdd-worker"})

    def test_only_agents_that_may_edit_can_use_bash_without_the_repo_sandbox(self):
        checked = 0
        for f in sorted(self.AGENTS.glob("*.md")):
            m = self.meta(f)
            if "bash" in m["tools"] and not m["tools"] & {"edit", "write"}:
                checked += 1
                self.assertEqual(m.get("sandbox"), "readonly-repo", f"{f.name} has bash but can write to the repo")
        self.assertEqual(checked, 3)

    def test_agents_that_edit_declare_no_sandbox(self):
        self.assertNotIn("sandbox", self.meta(self.AGENTS / "tdd-worker.md"))

    def test_planner_stays_free_of_bash(self):
        self.assertNotIn("bash", self.meta(self.AGENTS / "planner.md")["tools"])


if __name__ == "__main__":
    unittest.main()
