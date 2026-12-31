#!/usr/bin/env python3
"""What each outside agent can do in read-only review, how callers see it, and `--needs` dispatch."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
import unittest.mock

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from outside_agents import argv as oa_argv  # noqa: E402
from outside_agents import catalog as oa_catalog  # noqa: E402
from outside_agents import classify as oa_classify  # noqa: E402
from outside_agents import commands as oa_commands  # noqa: E402
from outside_agents import runner as oa_runner  # noqa: E402
from outside_agents import telemetry as oa_telemetry  # noqa: E402
from test_outside_scopes import _init_repo  # noqa: E402

KIRO_DENIAL = "The user rejected this tool call: this non-interactive run does not allow this call."
SHELL_MARKERS = ("execute_bash", "Bash")


def _flat(argv):
    return " ".join(argv)


class TestCapabilityTableMatchesArgv(unittest.TestCase):
    """The table callers read must not drift from the permissions build_argv really grants."""

    def setUp(self):
        oa_catalog.load_models()

    def _argv(self, name, allow_exec=False):
        model = "anthropic/claude-x" if name == "direct:pi" else None
        with unittest.mock.patch.object(oa_argv, "_acp_gateway_url", return_value="http://127.0.0.1:1"):
            return oa_argv.build_argv(name, "p", "review", False, model=model, allow_exec=allow_exec)

    def test_every_agent_has_a_declared_capability_set(self):
        for name in oa_catalog.KINDS:
            caps = oa_catalog.capabilities(name)
            self.assertLessEqual(set(caps), {"read", "grep", "git_read"}, name)
            self.assertIn("read", caps, name)

    def test_agents_without_git_read_get_no_shell_in_plain_review(self):
        for name in oa_catalog.KINDS:
            if "git_read" in oa_catalog.capabilities(name):
                continue
            argv = self._argv(name)
            text = _flat(argv)
            for marker in SHELL_MARKERS:
                self.assertNotIn(marker, text, f"{name} is declared without git_read but argv has {marker}")
            if name == "direct:pi":
                self.assertNotIn("bash", argv[argv.index("--tools") + 1].split(","))

    def test_agents_with_git_read_really_get_a_git_capable_policy(self):
        evidence = {
            "kiro-gw:claude": "Bash(git show *)",
            "kiro-gw:gpt": "-s read-only",
            "direct:gpt": "-s read-only",
            "agy:gemini": "--settings",
        }
        declared = {n for n in oa_catalog.KINDS if "git_read" in oa_catalog.capabilities(n)}
        self.assertEqual(declared, set(evidence))
        for name, marker in evidence.items():
            self.assertIn(marker, _flat(self._argv(name)), name)

    def test_kiro_cli_is_the_documented_no_git_case(self):
        self.assertNotIn("git_read", oa_catalog.capabilities("kiro-cli:claude"))
        self.assertNotIn("git_read", oa_catalog.capabilities("kiro-cli:gpt"))

    def test_allow_exec_adds_git_read_except_where_exec_is_refused(self):
        self.assertIn("git_read", oa_catalog.capabilities("kiro-cli:claude", allow_exec=True))
        self.assertIn("execute_bash", _flat(self._argv("kiro-cli:claude", allow_exec=True)))
        self.assertNotIn("git_read", oa_catalog.capabilities("kiro-acp:claude", allow_exec=True))


class TestKiroCliReviewNote(unittest.TestCase):
    def setUp(self):
        oa_catalog.load_models()

    def test_plain_review_prompt_says_shell_is_unavailable_without_claiming_a_diff(self):
        for name in ("kiro-cli:claude", "kiro-cli:gpt"):
            prompt = oa_argv.build_argv(name, "Review the change", "review", False)[-1]
            self.assertTrue(prompt.endswith("Review the change"), name)
            self.assertIn("shell", prompt.lower(), name)
            self.assertNotIn("diff is in the prompt", prompt, name)
            self.assertIn("cannot establish", prompt, name)

    def test_exec_review_and_other_agents_keep_the_prompt_unchanged(self):
        self.assertEqual(oa_argv.build_argv("kiro-cli:claude", "X", "review", False, allow_exec=True)[-1], "X")
        self.assertEqual(oa_argv.build_argv("kiro-cli:claude", "X", "delegate", False)[-1], "X")
        self.assertEqual(oa_argv.build_argv("kiro-gw:gpt", "X", "review", False)[-1][-1:], "X")


class TestDenialClassification(unittest.TestCase):
    def test_kiro_cli_refusal_is_a_tool_denial_when_the_run_fails(self):
        self.assertTrue(oa_classify.TOOL_DENIAL_RE.search(KIRO_DENIAL))
        self.assertEqual(oa_classify._classify_output(1, "", KIRO_DENIAL)[0], "error")

    def test_a_successful_review_that_quotes_the_denial_or_says_does_not_allow_stays_ok(self):
        review = f'The schema does not allow extra keys. The log shows "{KIRO_DENIAL}", which confirms the issue.'
        self.assertEqual(oa_classify._classify_output(0, review, "")[0], "ok")
        self.assertEqual(oa_classify._classify_output(0, review, "noise", inspect_rc0_stderr=False)[0], "ok")


class TestOversizedPrompt(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = pathlib.Path(os.path.realpath(td.name))
        self.agent = self.base / "home" / ".pi" / "agent"
        self.agent.mkdir(parents=True)
        self.repo = _init_repo(self.base / "repo-a")
        (self.agent / "host-local.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "outsideAgents": ["kiro-cli:claude", "kiro-cli:gpt"],
                    "outsideAgentScopes": [
                        {"repo": str(self.repo), "agents": ["kiro-cli:claude", "kiro-cli:gpt"], "allow": ["review"]}
                    ],
                }
            ),
            encoding="utf-8",
        )
        env = unittest.mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.base / "home"),
                "PI_CODING_AGENT_DIR": str(self.agent),
                "OUTSIDE_AGENT_DIR": str(self.agent),
                "H2_LIMITS_FILE": str(self.agent / "state" / "limits.json"),
                "H2_WORKFLOW_DISABLE_QUOTA": "1",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def _run(self, prompt, *extra):
        calls = []

        def fake(name, *a, **kw):
            calls.append(name)
            return ("ok", "LGTM")

        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = oa_commands.main(
                ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), *extra, prompt]
            )
        return rc, calls, err.getvalue()

    def test_prompt_over_the_limit_fails_before_any_agent_starts_with_a_clear_message(self):
        rc, calls, err = self._run("x" * (oa_commands.MAX_PROMPT_BYTES + 1))
        self.assertEqual((rc, calls), (2, []))
        self.assertIn("too large", err)
        self.assertIn(str(oa_commands.MAX_PROMPT_BYTES), err)

    def test_limit_counts_utf8_bytes_not_characters(self):
        rc, calls, _ = self._run("\u4e2d" * (oa_commands.MAX_PROMPT_BYTES // 3 + 1))
        self.assertEqual((rc, calls), (2, []))

    def test_prompt_at_the_limit_still_runs(self):
        rc, calls, _ = self._run("x" * oa_commands.MAX_PROMPT_BYTES)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)

    def test_a_prompt_that_is_not_valid_utf8_is_measured_not_crashed_on(self):
        rc, calls, err = self._run("\udcff" * (oa_commands.MAX_PROMPT_BYTES + 1))
        self.assertEqual((rc, calls), (2, []))
        self.assertIn("too large", err)

    def test_a_prompt_with_a_nul_byte_is_refused_with_exit_2(self):
        rc, calls, err = self._run("p\0q")
        self.assertEqual((rc, calls), (2, []))
        self.assertIn("NUL", err)

    def test_a_too_large_command_line_falls_through_to_an_agent_that_can_take_it(self):
        (self.agent / "host-local.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "outsideAgents": ["kiro-gw:claude", "kiro-cli:claude"],
                    "kiroGateway": {"mode": "local"},
                    "outsideAgentScopes": [
                        {"repo": str(self.repo), "agents": ["kiro-gw:claude", "kiro-cli:claude"], "allow": ["review"]}
                    ],
                }
            ),
            encoding="utf-8",
        )
        seen = []

        def fake(name, *a, **kw):
            seen.append(name)
            if name == "kiro-gw:claude":
                return ("too_large", "prompt is too large for kiro-gw:claude: its command line has a 600315-byte argument")
            return ("ok", "LGTM")

        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = oa_commands.main(
                ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "--needs", "git_read", "x"]
            )
        self.assertEqual((rc, seen), (2, ["kiro-gw:claude"]), "only agent left after --needs: nothing to fall back to")
        self.assertIn("too large", err.getvalue())
        seen.clear()
        with (
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake),
            unittest.mock.patch.object(oa_commands, "order_candidates", side_effect=lambda c, *a, **k: (["kiro-gw:claude", "kiro-cli:claude"], [])),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            rc = oa_commands.main(
                ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "x"]
            )
        self.assertEqual((rc, seen), (0, ["kiro-gw:claude", "kiro-cli:claude"]), err.getvalue())
        self.assertIn("trying next candidate", err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            seen.clear()
            rc = oa_commands.main(
                ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "--agent", "kiro-gw:claude", "x"]
            )
        self.assertEqual(rc, 2)
        self.assertIn("too large", err.getvalue())

    def test_prompt_file_over_the_limit_is_refused_too(self):
        f = self.base / "big.txt"
        f.write_text("x" * (oa_commands.MAX_PROMPT_BYTES + 1), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = oa_commands.main(
                ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "--prompt-file", str(f)]
            )
        self.assertEqual(rc, 2)
        self.assertIn("too large", err.getvalue())


class TestFinalArgvSize(unittest.TestCase):
    """A shell wrapper can expand a prompt: every ' in it becomes five bytes after shlex.join."""

    def setUp(self):
        oa_catalog.load_models()

    def _run_one(self, name, prompt):
        with (
            unittest.mock.patch.object(oa_runner, "_repo_root", return_value=None),
            unittest.mock.patch.object(oa_runner.subprocess, "Popen", side_effect=AssertionError("launched")) as popen,
        ):
            result = oa_runner.run_one(name, prompt, "review", False, 5, None)
        return result, popen

    def test_quote_heavy_prompt_under_the_raw_limit_is_refused_for_the_shell_wrapped_runners(self):
        prompt = "'" * oa_commands.MAX_PROMPT_BYTES
        for name in ("kiro-gw:claude", "kiro-gw:gpt"):
            argv = oa_argv.build_argv(name, prompt, "review", False)
            self.assertGreater(max(len(a.encode()) for a in argv), oa_runner.MAX_ARG_BYTES, name)
            (cls, msg), popen = self._run_one(name, prompt)
            self.assertEqual(cls, "too_large", name)
            self.assertIn("too large", msg, name)
            popen.assert_not_called()

    def test_the_same_prompt_is_fine_for_a_runner_that_does_not_wrap(self):
        class Stop(Exception):
            pass

        with (
            unittest.mock.patch.object(oa_runner, "_repo_root", return_value=None),
            unittest.mock.patch.object(oa_runner.subprocess, "Popen", side_effect=Stop) as popen,
        ):
            with self.assertRaises(Stop):
                oa_runner.run_one("kiro-cli:claude", "'" * oa_commands.MAX_PROMPT_BYTES, "review", False, 5, None)
        popen.assert_called_once()


class TestNeedsAndStatus(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = pathlib.Path(os.path.realpath(td.name))
        self.agent = self.base / "home" / ".pi" / "agent"
        self.agent.mkdir(parents=True)
        self.repo = _init_repo(self.base / "repo-a")
        self.other = _init_repo(self.base / "repo-b")
        env = unittest.mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.base / "home"),
                "PI_CODING_AGENT_DIR": str(self.agent),
                "OUTSIDE_AGENT_DIR": str(self.agent),
                "H2_LIMITS_FILE": str(self.agent / "state" / "limits.json"),
                "H2_WORKFLOW_DISABLE_QUOTA": "1",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def _host(self, agents, scope_agents=None, allow=("review",)):
        (self.agent / "host-local.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "outsideAgents": agents,
                    "kiroGateway": {"mode": "local"},
                    "outsideAgentScopes": [
                        {"repo": str(self.repo), "agents": scope_agents or agents, "allow": list(allow)}
                    ],
                }
            ),
            encoding="utf-8",
        )

    def _run(self, argv):
        calls = []

        def fake(name, *args, **kw):
            calls.append((name, args, kw))
            return ("ok", "LGTM")

        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = oa_commands.main(argv)
        return rc, [c[0] for c in calls], out.getvalue(), err.getvalue()

    def _review(self, *extra):
        return self._run(["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), *extra, "check"])

    def test_needs_git_read_skips_kiro_cli_even_though_it_sorts_first(self):
        self._host(["kiro-cli:claude", "kiro-gw:claude"])
        rc, calls, _, _ = self._review("--needs", "git_read")
        self.assertEqual((rc, calls), (0, ["kiro-gw:claude"]))
        rc, calls, _, _ = self._review()
        self.assertEqual((rc, calls), (0, ["kiro-cli:claude"]))

    def test_needs_with_no_capable_candidate_fails_without_launching_anything(self):
        self._host(["kiro-cli:claude", "kiro-cli:gpt"])
        rc, calls, _, err = self._review("--needs", "git_read")
        self.assertEqual((rc, calls), (2, []))
        self.assertIn("git_read", err)
        self.assertIn("prompt", err)

    def test_pinned_agent_that_lacks_the_need_errors_instead_of_switching(self):
        self._host(["kiro-cli:claude", "kiro-gw:claude"])
        rc, calls, _, _ = self._review("--agent", "kiro-cli:claude", "--needs", "git_read")
        self.assertEqual((rc, calls), (2, []))

    def test_needs_cannot_reach_an_agent_the_scope_excludes(self):
        self._host(["kiro-cli:claude", "kiro-gw:claude"], scope_agents=["kiro-cli:claude"])
        rc, calls, _, _ = self._review("--needs", "git_read")
        self.assertEqual((rc, calls), (2, []))

    def test_needs_does_not_enable_exec_or_bypass_the_scope_check(self):
        self._host(["kiro-cli:claude"], allow=("review",))
        rc, calls, _, _ = self._review("--allow-exec", "--needs", "git_read")
        self.assertEqual((rc, calls), (2, []))
        rc, calls, _, _ = self._run(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.other), "--needs", "git_read", "check"]
        )
        self.assertEqual((rc, calls), (2, []))

    def test_needs_is_a_closed_enum_and_review_only(self):
        self._host(["kiro-gw:claude"], allow=("review", "investigate"))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self._review("--needs", "write")
        rc, calls, _, err = self._run(
            ["run", "--purpose", "investigate", "--from", "gemini", "--cwd", str(self.repo), "--needs", "git_read", "check"]
        )
        self.assertEqual((rc, calls), (2, []))
        self.assertIn("review", err)

    def test_status_json_reports_capabilities_for_listed_agents(self):
        self._host(["kiro-cli:claude", "kiro-gw:claude"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(oa_commands.main(["status", "--json"]), 0)
        caps = json.loads(out.getvalue())["capabilities"]
        self.assertEqual(sorted(caps), ["kiro-cli:claude", "kiro-gw:claude"])
        self.assertNotIn("git_read", caps["kiro-cli:claude"])
        self.assertIn("git_read", caps["kiro-gw:claude"])

    def test_status_json_with_cwd_shows_only_in_scope_agents_and_nothing_when_unmatched(self):
        self._host(["kiro-cli:claude", "kiro-gw:claude"], scope_agents=["kiro-gw:claude"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            oa_commands.main(["status", "--json", "--cwd", str(self.repo)])
        data = json.loads(out.getvalue())
        self.assertEqual(sorted(data["capabilities"]), ["kiro-gw:claude"])
        self.assertEqual(data["agents"], ["kiro-gw:claude"])
        self.assertEqual(data["runners"], ["kiro-gw"])
        self.assertEqual(data["families"], ["claude"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            oa_commands.main(["status", "--json", "--cwd", str(self.other)])
        data = json.loads(out.getvalue())
        self.assertEqual(data["capabilities"], {})
        self.assertEqual((data["agents"], data["runners"], data["families"]), ([], [], []))


if __name__ == "__main__":
    unittest.main()
