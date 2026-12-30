#!/usr/bin/env python3
"""Tests for fail-closed outsideAgentScopes enforcement, status --cwd, and symlinked launcher."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from outside_agents import commands as oa_commands  # noqa: E402
from outside_agents import runner as oa_runner  # noqa: E402
from outside_agents import scopes as oa_scopes  # noqa: E402
from outside_agents import state as oa_state  # noqa: E402
from outside_agents import telemetry as oa_telemetry  # noqa: E402


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _init_repo(path: pathlib.Path) -> pathlib.Path:
    env = _clean_git_env()
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, env=env)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "init"],
        check=True,
        env=env,
    )
    return path


class TestOutsideAgentScopes(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.base = pathlib.Path(os.path.realpath(self.td.name))
        self.home = self.base / "home"
        self.agent = self.home / ".pi" / "agent"
        self.agent.mkdir(parents=True)
        self.repo = _init_repo(self.base / "repo-a")
        self.other_repo = _init_repo(self.base / "repo-b")
        env = unittest.mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "PI_CODING_AGENT_DIR": str(self.agent),
                "OUTSIDE_AGENT_DIR": str(self.agent),
                "H2_LIMITS_FILE": str(self.agent / "state" / "limits.json"),
                "H2_WORKFLOW_DISABLE_QUOTA": "1",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def _write_host_local(self, data: dict) -> pathlib.Path:
        p = self.agent / "host-local.json"
        p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return p

    def _run_cmd(self, argv: list[str], run_side_effect=None):
        calls: list[str] = []

        def fake_run(name, *args, **kw):
            calls.append(name)
            if run_side_effect:
                return run_side_effect(name, *args, **kw)
            return ("ok", "LGTM")

        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake_run),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = oa_commands.main(argv)
        return rc, calls, out.getvalue(), err.getvalue()

    def test_1b_fail_closed_when_host_local_or_scopes_absent_or_empty_or_corrupt(self):
        # 1. Missing host-local.json (even with legacy outside-agents.conf present) -> exit 2
        (self.agent / "outside-agents.conf").write_text("direct:claude\n", encoding="utf-8")
        rc, calls, _, err = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])
        self.assertIn("outsideAgentScopes", err)

        # 2. Valid host-local.json without outsideAgentScopes key -> exit 2
        self._write_host_local({"schemaVersion": 2, "outsideAgents": ["direct:claude"]})
        rc, calls, _, err = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])
        self.assertIn("outsideAgentScopes", err)

        # 3. Empty outsideAgentScopes: [] -> exit 2
        self._write_host_local({"schemaVersion": 2, "outsideAgents": ["direct:claude"], "outsideAgentScopes": []})
        rc, calls, _, err = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        # 4. Corrupt JSON in host-local.json -> exit 2 (never falls back to legacy conf)
        (self.agent / "host-local.json").write_text("{corrupt", encoding="utf-8")
        rc, calls, _, err = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

    def test_2a_rejects_direct_pi_aliases_unknown_keys_bad_allow_and_duplicate_repos(self):
        wt = self.base / "repo-a-wt"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "wt-dup", str(wt)],
            check=True,
            env=_clean_git_env(),
        )
        sym = self.base / "repo-a-link"
        sym.symlink_to(self.repo)

        bad_entries = [
            ("direct:pi disallowed", [{"repo": str(self.repo), "agents": ["direct:pi"]}]),
            ("legacy alias rejected", [{"repo": str(self.repo), "agents": ["claude"]}]),
            ("unknown agent rejected", [{"repo": str(self.repo), "agents": ["direct:nope"]}]),
            ("empty agents rejected", [{"repo": str(self.repo), "agents": []}]),
            ("duplicate agents rejected", [{"repo": str(self.repo), "agents": ["direct:claude", "direct:claude"]}]),
            ("relative repo rejected", [{"repo": "relative/path", "agents": ["direct:claude"]}]),
            ("unknown key rejected", [{"repo": str(self.repo), "agents": ["direct:claude"], "extra": True}]),
            ("bad allow token rejected", [{"repo": str(self.repo), "agents": ["direct:claude"], "allow": ["exec"]}]),
            ("empty allow rejected", [{"repo": str(self.repo), "agents": ["direct:claude"], "allow": []}]),
            ("duplicate allow rejected", [{"repo": str(self.repo), "agents": ["direct:claude"], "allow": ["review", "review"]}]),
            (
                "duplicate via linked worktree rejected",
                [
                    {"repo": str(self.repo), "agents": ["direct:claude"]},
                    {"repo": str(wt), "agents": ["agy:gemini"]},
                ],
            ),
            (
                "duplicate via symlink rejected",
                [
                    {"repo": str(self.repo), "agents": ["direct:claude"]},
                    {"repo": str(sym), "agents": ["agy:gemini"]},
                ],
            ),
        ]
        for label, scopes_cfg in bad_entries:
            with self.subTest(label):
                self._write_host_local(
                    {
                        "schemaVersion": 2,
                        "outsideAgents": ["direct:claude", "agy:gemini", "direct:pi"],
                        "outsideAgentScopes": scopes_cfg,
                    }
                )
                rc, calls, _, err = self._run_cmd(
                    ["run", "--purpose", "review", "--from", "openai", "--cwd", str(self.repo), "check"]
                )
                self.assertEqual(rc, 2, f"{label}: expected exit 2, got err={err!r}")
                self.assertEqual(calls, [], f"{label}: must not launch agent")

    def test_repo_matching_covers_subdir_symlink_worktree_and_isolates_nested_sibling_nongit_and_git_dir(self):
        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:claude"],
                "outsideAgentScopes": [{"repo": str(self.repo), "agents": ["direct:claude"]}],
            }
        )
        sub = self.repo / "pkg" / "sub"
        sub.mkdir(parents=True)
        sym = self.base / "link-to-sub"
        sym.symlink_to(sub)
        wt = self.base / "repo-a-wt2"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "wt-match", str(wt)],
            check=True,
            env=_clean_git_env(),
        )

        # Positive matches: root, subdir, symlink, linked worktree, omitted --cwd inside authorized repo
        for target in (self.repo, sub, sym, wt):
            with self.subTest(match=str(target)):
                rc, calls, _, err = self._run_cmd(
                    ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(target), "check"]
                )
                self.assertEqual(rc, 0, err)
                self.assertEqual(calls, ["direct:claude"])

        prev_cwd = os.getcwd()
        try:
            os.chdir(sub)
            rc, calls, _, err = self._run_cmd(["run", "--purpose", "review", "--from", "gemini", "check"])
            self.assertEqual(rc, 0, err)
            self.assertEqual(calls, ["direct:claude"])
        finally:
            os.chdir(prev_cwd)

        # Negative isolation: sibling repo, nested repo inside authorized repo, clone, non-git dir, ambient GIT_DIR spoof
        nested = _init_repo(self.repo / "vendor" / "nested")
        clone = self.base / "repo-a-clone"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone)], check=True, env=_clean_git_env())
        nongit = self.base / "plain-dir"
        nongit.mkdir()

        for target in (self.other_repo, nested, clone, nongit):
            with self.subTest(denied=str(target)):
                rc, calls, _, _ = self._run_cmd(
                    ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(target), "check"]
                )
                self.assertEqual(rc, 2)
                self.assertEqual(calls, [])

        # Ambient GIT_DIR pointing to authorized repo must not authorize another directory
        with unittest.mock.patch.dict(os.environ, {"GIT_DIR": str(self.repo / ".git")}):
            rc, calls, _, _ = self._run_cmd(
                ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.other_repo), "check"]
            )
            self.assertEqual(rc, 2)
            self.assertEqual(calls, [])

        # Omitted --cwd in an unauthorized directory fails closed
        prev_cwd = os.getcwd()
        try:
            os.chdir(nongit)
            rc, calls, _, _ = self._run_cmd(["run", "--purpose", "review", "--from", "gemini", "check"])
            self.assertEqual(rc, 2)
            self.assertEqual(calls, [])
        finally:
            os.chdir(prev_cwd)

    def test_enforcement_bounds_pinned_kiro_acp_fallback_direct_pi_and_capabilities(self):
        # Default allow is ["review"] only; scope allows only direct:claude and direct:gpt (NOT agy:gemini, NOT kiro-acp, NOT direct:pi)
        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:gpt", "direct:claude", "agy:gemini", "direct:pi"],
                "outsideAgentScopes": [{"repo": str(self.repo), "agents": ["direct:gpt", "direct:claude"]}],
            }
        )
        # Pinned unapproved agent -> exit 2
        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "openai", "--agent", "agy:gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        # direct:pi pinned -> exit 2 (2A)
        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "openai", "--agent", "direct:pi", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        # kiro-acp bypasses outsideAgents, so scope must still block it when unlisted
        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--runner", "kiro-acp", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        # Fallback containment: direct:gpt rate-limits -> falls back to direct:claude, NEVER agy:gemini
        def fail_gpt(name, *args, **kw):
            if name == "direct:gpt":
                return ("rate_limit", "You've hit your usage limit. Try again in 2 days.")
            return ("ok", "LGTM")

        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"],
            run_side_effect=fail_gpt,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["direct:gpt", "direct:claude"])
        self.assertNotIn("agy:gemini", calls)

        # Default allow=["review"] refuses review --allow-exec, investigate, delegate, delegate --allow-edits
        for extra in (
            ["--purpose", "review", "--allow-exec"],
            ["--purpose", "investigate"],
            ["--purpose", "delegate"],
            ["--purpose", "delegate", "--allow-edits"],
        ):
            with self.subTest(disallowed=extra):
                rc, calls, _, _ = self._run_cmd(
                    ["run", *extra, "--from", "gemini", "--agent", "direct:claude", "--cwd", str(self.repo), "check"]
                )
                self.assertEqual(rc, 2)
                self.assertEqual(calls, [])

        # Explicitly granting review-exec, investigate, delegate, delegate-edits enables each corresponding mode
        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:claude"],
                "outsideAgentScopes": [
                    {
                        "repo": str(self.repo),
                        "agents": ["direct:claude", "kiro-acp:claude"],
                        "allow": ["review-exec", "investigate", "delegate", "delegate-edits"],
                    }
                ],
            }
        )
        # Plain review is NOT granted when only review-exec is listed
        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--agent", "direct:claude", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        for extra in (
            ["--purpose", "review", "--allow-exec"],
            ["--purpose", "investigate"],
            ["--purpose", "delegate"],
            ["--purpose", "delegate", "--allow-edits"],
        ):
            with self.subTest(allowed=extra):
                rc, calls, _, err = self._run_cmd(
                    ["run", *extra, "--from", "gemini", "--agent", "direct:claude", "--cwd", str(self.repo), "check"]
                )
                self.assertEqual(rc, 0, err)
                self.assertEqual(calls, ["direct:claude"])

        # kiro-acp allowed when explicitly listed in scope agents
        rc, calls, _, err = self._run_cmd(
            ["run", "--purpose", "delegate", "--from", "gemini", "--runner", "kiro-acp", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(calls, ["kiro-acp:claude"])

    def test_status_cwd_reports_scope_without_leaking_other_repo_paths(self):
        secret_repo = _init_repo(self.base / "secret-client-repo")
        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:claude", "agy:gemini"],
                "outsideAgentScopes": [
                    {"repo": str(secret_repo), "agents": ["direct:claude"], "allow": ["review"]},
                    {"repo": str(self.repo), "agents": ["direct:claude", "agy:gemini"], "allow": ["review", "review-exec"]},
                ],
            }
        )

        # Matched --json
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = oa_commands.main(["status", "--cwd", str(self.repo), "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(
            data["scope"],
            {
                "configured": True,
                "matched": True,
                "agents": ["direct:claude", "agy:gemini"],
                "allow": ["review", "review-exec"],
                "error": None,
            },
        )
        self.assertNotIn("secret-client-repo", out.getvalue() + err.getvalue())

        # Unmatched human + json never leaks secret-client-repo or repo-a paths
        for extra in ([], ["--json"]):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = oa_commands.main(["status", "--cwd", str(self.other_repo), *extra])
            self.assertEqual(rc, 0)
            combined = out.getvalue() + err.getvalue()
            self.assertNotIn("secret-client-repo", combined)
            self.assertNotIn("repo-a", combined)
            if "--json" in extra:
                scope = json.loads(out.getvalue())["scope"]
                self.assertEqual(scope["configured"], True)
                self.assertEqual(scope["matched"], False)
                self.assertEqual(scope["agents"], [])
                self.assertEqual(scope["allow"], [])

        # Nonexistent --cwd exits 2
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = oa_commands.main(["status", "--cwd", str(self.base / "does-not-exist")])
        self.assertEqual(rc, 2)

    def test_symlinked_outside_agent_launcher_works_from_another_directory(self):
        self._write_host_local({"schemaVersion": 2, "outsideAgents": ["direct:claude"]})
        link1 = self.base / "bin" / "outside-agent-mid"
        link2 = self.base / "bin" / "outside-agent"
        link1.parent.mkdir(parents=True)
        link1.symlink_to(SCRIPTS / "outside-agent.sh")
        link2.symlink_to("outside-agent-mid")
        other_cwd = self.base / "somewhere-else"
        other_cwd.mkdir()

        r = subprocess.run(
            [str(link2), "status", "--json"],
            cwd=str(other_cwd),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["agents"], ["direct:claude"])

        # Symlink inside a directory with spaces also works
        spaced = self.base / "dir with spaces" / "outside-agent"
        spaced.parent.mkdir(parents=True)
        spaced.symlink_to(os.path.relpath(link2, spaced.parent))
        r_spaced = subprocess.run(
            [str(spaced), "status", "--json"],
            cwd=str(other_cwd),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(r_spaced.returncode, 0, r_spaced.stderr)
        self.assertEqual(json.loads(r_spaced.stdout)["agents"], ["direct:claude"])

        # Circular symlink in $0 fails fast with exit 2 instead of looping forever
        loop_a = self.base / "bin" / "loop-a"
        loop_b = self.base / "bin" / "loop-b"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        r_loop = subprocess.run(
            ["bash", "-c", '. "$1"', str(loop_a), str(SCRIPTS / "outside-agent.sh")],
            cwd=str(other_cwd),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r_loop.returncode, 2)
        self.assertIn("too many symlink", r_loop.stderr)

    def test_subdirectory_repo_entry_is_rejected_and_does_not_widen_to_parent(self):
        sub = self.repo / "public-pkg"
        sub.mkdir()
        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:claude"],
                "outsideAgentScopes": [{"repo": str(sub), "agents": ["direct:claude"]}],
            }
        )
        loaded = oa_scopes.load_scopes(self.agent)
        self.assertIsNotNone(loaded.error)
        self.assertIn("repository root", loaded.error or "")
        rc, calls, _, err = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])
        self.assertNotIn("public-pkg", err)

    def test_forged_dot_git_pointer_is_rejected_while_registered_worktree_matches_both_ways(self):
        # Unrelated dir with forged `.git` file pointing at authorized repo's .git is NOT a registered worktree
        fake = self.base / "fake-unregistered"
        fake.mkdir()
        (fake / "private.txt").write_text("secret\n", encoding="utf-8")
        (fake / ".git").write_text(f"gitdir: {self.repo / '.git'}\n", encoding="utf-8")

        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:claude"],
                "outsideAgentScopes": [{"repo": str(self.repo), "agents": ["direct:claude"]}],
            }
        )
        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(fake), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        # Real registered worktree configured as repo still matches main repo, and still rejects fake
        wt = self.base / "wt-registered"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "wt-b", str(wt)],
            check=True,
            env=_clean_git_env(),
        )
        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:claude"],
                "outsideAgentScopes": [{"repo": str(wt), "agents": ["direct:claude"]}],
            }
        )
        rc_main, calls_main, _, err_main = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc_main, 0, err_main)
        self.assertEqual(calls_main, ["direct:claude"])
        rc_fake, calls_fake, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(fake), "check"]
        )
        self.assertEqual(rc_fake, 2)
        self.assertEqual(calls_fake, [])

    def test_status_cwd_and_run_do_not_leak_raw_malformed_keys_or_values(self):
        secret_token = "/clients/secret-acme-corp"
        bad_payloads = [
            [{secret_token: ["direct:claude"]}],
            [{"repo": str(self.repo), "agents": [secret_token]}],
            [{"repo": str(self.repo), "agents": ["direct:claude"], "allow": [secret_token]}],
        ]
        for scopes in bad_payloads:
            with self.subTest(scopes=scopes):
                self._write_host_local(
                    {"schemaVersion": 2, "outsideAgents": ["direct:claude"], "outsideAgentScopes": scopes}
                )
                for extra in ([], ["--json"]):
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        rc = oa_commands.main(["status", "--cwd", str(self.other_repo), *extra])
                    self.assertEqual(rc, 0)
                    self.assertNotIn(secret_token, out.getvalue() + err.getvalue())
                rc, calls, out_run, err_run = self._run_cmd(
                    ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.other_repo), "check"]
                )
                self.assertEqual(rc, 2)
                self.assertEqual(calls, [])
                self.assertNotIn(secret_token, out_run + err_run)

    def test_malformed_host_local_nul_surrogate_deep_json_and_bad_legacy_conf_exit_2_without_crashing(self):
        from host_sync import doctor

        # 1. NUL byte in repo path -> clean error, exit 2, doctor does not crash
        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:claude"],
                "outsideAgentScopes": [{"repo": "/tmp/bad\x00repo", "agents": ["direct:claude"]}],
            }
        )
        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])
        checks = {c.name: c for c in doctor.diagnose(agent_dir=self.agent)}
        self.assertFalse(checks["outsideAgentScopes"].ok)

        # 2. Lone surrogate in repo path -> clean error, status --cwd prints valid UTF-8, exit 2 on run
        (self.agent / "host-local.json").write_text(
            '{"schemaVersion":2,"outsideAgents":["direct:claude"],"outsideAgentScopes":[{"repo":"/a\\ud800","agents":["direct:claude"]}]}',
            encoding="utf-8",
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(oa_commands.main(["status", "--cwd", str(self.repo), "--json"]), 0)
        out.getvalue().encode("utf-8")  # must not raise UnicodeEncodeError
        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        # 3. Deeply nested JSON -> RecursionError caught cleanly (exit 2, doctor returns FAIL)
        (self.agent / "host-local.json").write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])
        checks = {c.name: c for c in doctor.diagnose(agent_dir=self.agent)}
        self.assertFalse(checks["host-local"].ok)

        # 4. Missing host-local.json + legacy outside-agents.conf is a directory -> exit 2, never IsADirectoryError
        (self.agent / "host-local.json").unlink()
        (self.agent / "outside-agents.conf").mkdir()
        rc, calls, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

    def test_ambient_git_config_count_and_cdpath_do_not_break_scopes_or_launcher(self):
        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:claude"],
                "outsideAgentScopes": [{"repo": str(self.repo), "agents": ["direct:claude"]}],
            }
        )
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "bad", "GIT_CONFIG_PARAMETERS": "'core.bare=true'"}):
            rc, calls, _, err = self._run_cmd(
                ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(self.repo), "check"]
            )
        self.assertEqual(rc, 0, err)
        self.assertEqual(calls, ["direct:claude"])

        # Exported CDPATH pointing at a decoy directory containing "scripts" must not break outside-agent.sh
        decoy = self.base / "cdpath-decoy"
        (decoy / "scripts").mkdir(parents=True)
        env = {**_clean_git_env(), "CDPATH": str(decoy)}
        r = subprocess.run(
            ["bash", "scripts/outside-agent.sh", "status", "--json"],
            cwd=str(SCRIPTS.parent),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["agents"], ["direct:claude"])

    def test_forged_dot_git_pointer_to_approved_submodule_is_rejected_by_scopes_and_sandbox(self):
        from outside_agent_sandbox import _repo_chain

        env = _clean_git_env()
        sub_src = _init_repo(self.base / "sub-src")
        super_repo = _init_repo(self.base / "super-repo")
        subprocess.run(
            ["git", "-C", str(super_repo), "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub"],
            check=True,
            env=env,
        )
        subprocess.run(
            ["git", "-C", str(super_repo), "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "add sub"],
            check=True,
            env=env,
        )
        approved_sub = super_repo / "sub"
        sub_gitdir = super_repo / ".git" / "modules" / "sub"
        self.assertTrue(sub_gitdir.is_dir())

        # Unrelated directory with a forged .git pointing at the submodule's gitdir (which has core.worktree set)
        evil = self.base / "evil-sub-spoof"
        evil.mkdir()
        (evil / "secret.txt").write_text("do not leak\n", encoding="utf-8")
        (evil / ".git").write_text(f"gitdir: {sub_gitdir}\n", encoding="utf-8")

        self._write_host_local(
            {
                "schemaVersion": 2,
                "outsideAgents": ["direct:claude"],
                "outsideAgentScopes": [{"repo": str(approved_sub), "agents": ["direct:claude"]}],
            }
        )
        # Real submodule matches
        rc_ok, calls_ok, _, err_ok = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(approved_sub), "check"]
        )
        self.assertEqual(rc_ok, 0, err_ok)
        self.assertEqual(calls_ok, ["direct:claude"])

        # Forged dir pointing at submodule gitdir MUST fail closed in run, status, and sandbox _repo_chain
        rc_evil, calls_evil, _, _ = self._run_cmd(
            ["run", "--purpose", "review", "--from", "gemini", "--cwd", str(evil), "check"]
        )
        self.assertEqual(rc_evil, 2)
        self.assertEqual(calls_evil, [])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(oa_commands.main(["status", "--cwd", str(evil), "--json"]), 0)
        self.assertFalse(json.loads(out.getvalue())["scope"]["matched"])
        self.assertEqual(_repo_chain(str(evil)), [])


if __name__ == "__main__":
    unittest.main()
