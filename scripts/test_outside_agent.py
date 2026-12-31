#!/usr/bin/env python3
"""Unit tests for outside_agent.py timeout policy."""

import pathlib
import sys
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from outside_agents import argv as oa_argv  # noqa: E402
from outside_agents import catalog as oa_catalog  # noqa: E402
from outside_agents import classify as oa_classify  # noqa: E402
from outside_agents import commands as oa_commands  # noqa: E402
from outside_agents import runner as oa_runner  # noqa: E402
from outside_agents import state as oa_state  # noqa: E402
from outside_agents import telemetry as oa_telemetry  # noqa: E402

SCRIPT_PATH = pathlib.Path(__file__).with_name("outside_agent.py")
_LIMITS_DIR = None
_TEST_REPO = None
_ENV_PATCH = None
_SCOPED_AGENTS = [k for k in oa_catalog.KINDS if k != "direct:pi"]
_ALL_ALLOW = ["review", "review-exec", "investigate", "delegate", "delegate-edits"]


def _write_test_scope(agent_dir: pathlib.Path, repo: pathlib.Path) -> None:
    import json
    (agent_dir / "host-local.json").write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "outsideAgentScopes": [
                    {"repo": str(repo), "agents": _SCOPED_AGENTS, "allow": _ALL_ALLOW}
                ],
            }
        ),
        encoding="utf-8",
    )


def setUpModule():
    # Never read or write the real ~/.pi/agent/state/limits.json from tests.
    import os
    import subprocess
    import tempfile
    global _LIMITS_DIR, _TEST_REPO, _ENV_PATCH
    _LIMITS_DIR = tempfile.TemporaryDirectory()
    _TEST_REPO = pathlib.Path(_LIMITS_DIR.name) / "repo"
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q", str(_TEST_REPO)], check=True, env=git_env)
    _write_test_scope(pathlib.Path(_LIMITS_DIR.name), _TEST_REPO)
    _ENV_PATCH = unittest.mock.patch.dict(os.environ, {'HOME': _LIMITS_DIR.name, 'PI_CODING_AGENT_DIR': _LIMITS_DIR.name, 'H2_LIMITS_FILE': str(pathlib.Path(_LIMITS_DIR.name) / 'limits.json')})
    _ENV_PATCH.start()


def tearDownModule():
    _ENV_PATCH.stop()
    _LIMITS_DIR.cleanup()


class TestOutsideAgentTimeout(unittest.TestCase):
    def setUp(self):
        import json
        import tempfile
        self.models_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.models_dir.cleanup)
        path = pathlib.Path(self.models_dir.name) / "models.json"
        path.write_text(json.dumps({name: {"better": f"{kind.family}-fixture-better", "normal": f"{kind.family}-fixture-normal"} for name, kind in oa_catalog.KINDS.items()}))
        patch = unittest.mock.patch.dict("os.environ", {"OUTSIDE_AGENT_MODELS": str(path)})
        patch.start()
        self.addCleanup(patch.stop)

    def test_real_catalog_has_models_for_known_agents(self):
        with unittest.mock.patch.dict("os.environ"):
            import os
            os.environ.pop("OUTSIDE_AGENT_MODELS", None)
            table = oa_catalog.load_models()
            for agent in oa_catalog.KINDS.keys() & table.keys():
                for purpose in oa_catalog.TIER_BY_PURPOSE:
                    with self.subTest(agent=agent, purpose=purpose):
                        self.assertIsNotNone(oa_catalog.model_for(agent, purpose))

    def test_ladder_derivation_maps_names_and_respects_pins(self):
        import json
        import os
        path = pathlib.Path(os.environ['OUTSIDE_AGENT_MODELS'])
        data = {
            'subagentTiers': {'strong': ['gpt-fixture-strong', 'claude-opus-fixture'], 'fast': ['claude-sonnet-fixture', 'gpt-fixture-fast']},
            'outsideAgentModelNames': {'direct:claude': {'claude-': 'generic', 'claude-opus-': 'mapped-{id}'}},
            'outsideAgents': {'kiro-gw:gpt': {'better': 'gpt-pinned'}},
        }
        path.write_text(json.dumps(data))
        self.assertEqual(oa_catalog.model_for('direct:claude', 'review'), 'mapped-claude-opus-fixture')
        self.assertEqual(oa_catalog.model_for('kiro-gw:gpt', 'review'), 'gpt-pinned')
        self.assertEqual(oa_catalog.model_for('kiro-gw:gpt', 'delegate'), 'gpt-fixture-fast')
        self.assertIsNone(oa_catalog.model_for('agy:gemini', 'review'))
        data['subagentTiers']['strong'][0] = 'gpt-fixture-new'
        path.write_text(json.dumps(data))
        self.assertEqual(oa_catalog.model_for('direct:gpt', 'review'), 'gpt-fixture-new')

    def test_real_catalog_exact_table(self):
        import os
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop('OUTSIDE_AGENT_MODELS', None)
            expected = {
                **{f'kiro-{runner}:claude': {'better': 'claude-opus-5.5', 'normal': 'claude-sonnet-5.5'} for runner in ('cli', 'gw', 'acp')},
                **{f'kiro-{runner}:gpt': {'better': 'gpt-5.6-terra', 'normal': 'gpt-6-luna'} for runner in ('cli', 'gw', 'acp')},
                'direct:claude': {'better': 'opus', 'normal': 'sonnet'},
                'direct:gpt': {'better': 'gpt-6.1-sol', 'normal': 'gpt-6.1-terra'},
                'agy:gemini': {'better': 'gemini-4-neon-medium', 'normal': 'gemini-4-hydrogen-medium'},
            }
            self.assertEqual(oa_catalog.load_models(), expected)

    def test_default_timeout_is_at_least_1200_for_all_purposes(self):
        for purpose in ("delegate", "review", "investigate"):
            self.assertGreaterEqual(oa_catalog.default_timeout(purpose), 1200)
            self.assertEqual(oa_catalog.resolve_timeout(None, purpose), 1200)

    def test_resolve_timeout_clamps_values_below_1200_and_preserves_higher(self):
        for purpose in ("delegate", "review", "investigate"):
            self.assertEqual(oa_catalog.resolve_timeout(1, purpose), 1200)
            self.assertEqual(oa_catalog.resolve_timeout(110, purpose), 1200)
            self.assertEqual(oa_catalog.resolve_timeout(1199, purpose), 1200)
            self.assertEqual(oa_catalog.resolve_timeout(1200, purpose), 1200)
            self.assertEqual(oa_catalog.resolve_timeout(1800, purpose), 1800)

    def test_order_candidates_rotates_lru_and_demotes_caller_for_investigate(self):
        conf = ["kiro-gw:claude", "kiro-gw:gpt", "agy:gemini"]
        now = datetime(2026, 12, 15, 5, 0, 0, tzinfo=timezone.utc)

        # Fresh state: caller=gemini -> non-caller kiro-gw:claude, kiro-gw:gpt first; agy:gemini last
        order1, _ = oa_state.order_candidates(conf, {}, now, "investigate", "gemini")
        self.assertEqual(order1, ["kiro-gw:claude", "kiro-gw:gpt", "agy:gemini"])

        # After kiro-gw:claude was used most recently, kiro-gw:gpt should be preferred next
        state = {"last_used": {"kiro-gw:claude": "2026-12-15T04:55:00+00:00"}}
        order2, _ = oa_state.order_candidates(conf, state, now, "review", "gemini")
        self.assertEqual(order2, ["kiro-gw:gpt", "kiro-gw:claude", "agy:gemini"])

        # After kiro-gw:gpt is used more recently than kiro-gw:claude, kiro-gw:claude rotates back to front
        state["last_used"]["kiro-gw:gpt"] = "2026-12-15T04:59:00+00:00"
        order3, _ = oa_state.order_candidates(conf, state, now, "investigate", "gemini")
        self.assertEqual(order3, ["kiro-gw:claude", "kiro-gw:gpt", "agy:gemini"])

        # Caller=claude during investigate still puts kiro-gw:claude last even if unused
        order4, _ = oa_state.order_candidates(conf, {}, now, "investigate", "claude")
        self.assertEqual(order4[-1], "kiro-gw:claude")

        # Malformed last_used (non-dict) must not crash
        for bad in (None, [], "bad"):
            order5, _ = oa_state.order_candidates(conf, {"last_used": bad}, now, "review", "gemini")
            self.assertEqual(order5, ["kiro-gw:claude", "kiro-gw:gpt", "agy:gemini"])

    def test_quota_order_and_precedence(self):
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        conf = ['kiro-cli:claude', 'direct:gpt', 'agy:gemini', 'direct:claude']
        records = {'last_used': {'kiro-cli:claude': '1', 'direct:gpt': '3', 'agy:gemini': '2', 'direct:claude': '4'}}
        quotas = {'kiro-cli:claude': (1, 0), 'direct:gpt': (0, 2), 'agy:gemini': (2, 0), 'direct:claude': (0, 2)}
        order, _ = oa_state.order_candidates(conf, records, now, 'review', 'unknown', quota=quotas)
        self.assertEqual(order, ['direct:gpt', 'direct:claude', 'kiro-cli:claude', 'agy:gemini'])
        quotas['direct:claude'] = (0, 1)
        order, _ = oa_state.order_candidates(conf, records, now, 'review', 'unknown', quota=quotas)
        self.assertEqual(order[:2], ['direct:claude', 'direct:gpt'])
        quotas['direct:gpt'] = (1, 9)
        order, _ = oa_state.order_candidates(conf, records, now, 'review', 'unknown', quota=quotas)
        self.assertLess(order.index('kiro-cli:claude'), order.index('direct:gpt'))
        records['auth'] = {'direct:claude': {'until': '2027-01-01T00:00:00+00:00'}}
        order, _ = oa_state.order_candidates(conf, records, now, 'review', 'unknown', quota=quotas)
        self.assertEqual(order[-1], 'direct:claude')

    def test_caller_family_wins_over_quota_for_review_and_delegate(self):
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        quotas = {'direct:claude': (0, 0), 'direct:gpt': (2, 9)}
        for purpose in ('review', 'investigate', 'delegate'):
            with self.subTest(purpose=purpose):
                order, _ = oa_state.order_candidates(['direct:claude', 'direct:gpt'], {}, now, purpose, 'claude', quota=quotas)
                self.assertEqual(order, ['direct:gpt', 'direct:claude'])

    def test_cmd_run_uses_cached_group_quota(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict('os.environ', {'PI_CODING_AGENT_DIR': tmp}):
            _write_test_scope(pathlib.Path(tmp), _TEST_REPO)
            path = pathlib.Path(tmp) / 'state' / 'quota-snapshot.json'
            path.parent.mkdir()
            path.write_text(json.dumps({'groups': {'claude-sub': {'band': 1, 'bucket': 8}, 'chatgpt-sub': {'band': 0, 'bucket': 1}}}))
            with (unittest.mock.patch.object(oa_state, 'read_conf', return_value=['direct:claude', 'direct:gpt']),
                  unittest.mock.patch.object(oa_state, 'load_state', return_value={'auth': {}, 'last_used': {}}),
                  unittest.mock.patch.object(oa_state, 'save_state'),
                  unittest.mock.patch.object(oa_runner, 'precheck', return_value=None),
                  unittest.mock.patch.object(oa_runner, 'run_one', return_value=('ok', 'done')) as run,
                  unittest.mock.patch.object(oa_telemetry, '_log_attempt'),
                  unittest.mock.patch.object(oa_telemetry, '_log_outside_run')):
                self.assertEqual(oa_commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', '--cwd', str(_TEST_REPO), 'task']), 0)
                self.assertEqual(run.call_args.args[0], 'direct:gpt')

    def test_missing_or_corrupt_cache_keeps_neutral_order(self):
        import tempfile
        import quota
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        conf = ['direct:claude', 'direct:gpt']
        records = {'last_used': {'direct:claude': '2', 'direct:gpt': '1'}}
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict('os.environ', {'PI_CODING_AGENT_DIR': tmp}):
            path = pathlib.Path(tmp) / 'state' / 'quota-snapshot.json'
            path.parent.mkdir()
            for contents in (None, b'{', b'\xff'):
                if contents is not None:
                    path.write_bytes(contents)
                groups = quota.cached_groups()
                order, _ = oa_state.order_candidates(conf, records, now, 'review', 'gemini', quota=groups)
                self.assertEqual(order, ['direct:gpt', 'direct:claude'])

    def test_acp_agents_build_read_only_argv_and_refuse_edits(self):
        oa_catalog.load_models()
        c_argv = oa_argv.build_argv("kiro-acp:claude", "review diff", "review", allow_edits=False)
        self.assertEqual(c_argv[0], "claude")
        self.assertIn("plan", c_argv)

        x_argv = oa_argv.build_argv("kiro-acp:gpt", "review diff", "review", allow_edits=False)
        self.assertEqual(x_argv[0], "codex")
        self.assertIn("read-only", x_argv)
        self.assertTrue(any("7789/v1" in a for a in x_argv))

        for name in ("kiro-acp:claude", "kiro-acp:gpt", "claude-kiro-acp", "codex-kiro-acp"):
            with self.assertRaises(ValueError):
                oa_argv.build_argv(name, "edit", "delegate", allow_edits=True)
            # precheck skips ACP gracefully on allow_edits instead of crashing run loop
            why = oa_runner.precheck(name, {}, purpose="delegate", allow_edits=True)
            self.assertIsNotNone(why)
            self.assertIn("read-only", why)

    def test_native_kiro_cli_agents_argv_and_tier_priority(self):
        oa_catalog.load_models()
        # review: read-only tools
        rev = oa_argv.build_argv("kiro-cli:claude", "review diff", "review", allow_edits=False)
        self.assertEqual(rev[:4], ["kiro-cli", "chat", "--no-interactive", "--model"])
        self.assertIn("--trust-tools=fs_read,grep,glob", rev)

        # investigate: read + bash (and legacy alias resolution works)
        inv = oa_argv.build_argv("kiro-codex", "check logs", "investigate", allow_edits=False)
        self.assertIn("--trust-tools=fs_read,grep,glob,execute_bash", inv)

        # delegate with allow_edits: read + write + bash
        ed = oa_argv.build_argv("kiro-cli:claude", "fix bug", "delegate", allow_edits=True, effort="high")
        self.assertIn("--trust-tools=fs_read,fs_write,grep,glob,execute_bash", ed)
        self.assertIn("--effort", ed)
        self.assertIn("high", ed)

        # Transport tier: kiro-cli stays ahead of :7788 kiro-gateway even after kiro-cli was used
        conf = ["kiro-cli:claude", "kiro-cli:gpt", "kiro-gw:claude", "kiro-gw:gpt", "agy:gemini"]
        now = datetime(2026, 12, 16, 2, 0, 0, tzinfo=timezone.utc)
        state = {
            "last_used": {
                "kiro-cli:claude": "2026-12-16T01:58:00+00:00",
                "kiro-cli:gpt": "2026-12-16T01:55:00+00:00",
            }
        }
        order, _ = oa_state.order_candidates(conf, state, now, "review", "gemini")
        self.assertEqual(order, ["kiro-cli:gpt", "kiro-cli:claude", "kiro-gw:claude", "kiro-gw:gpt", "agy:gemini"])

    def test_resolve_agent_legacy_aliases(self):
        self.assertEqual(oa_catalog.resolve_agent("claude-kiro"), "kiro-gw:claude")
        self.assertEqual(oa_catalog.resolve_agent("codex-kiro"), "kiro-gw:gpt")
        self.assertEqual(oa_catalog.resolve_agent("claude-kiro-acp"), "kiro-acp:claude")
        self.assertEqual(oa_catalog.resolve_agent("codex-kiro-acp"), "kiro-acp:gpt")
        self.assertEqual(oa_catalog.resolve_agent("kiro-claude"), "kiro-cli:claude")
        self.assertEqual(oa_catalog.resolve_agent("kiro-codex"), "kiro-cli:gpt")
        self.assertEqual(oa_catalog.resolve_agent("agy"), "agy:gemini")
        self.assertEqual(oa_catalog.resolve_agent("kiro-cli:claude"), "kiro-cli:claude")

    def test_tier_override_selects_requested_tier_model(self):
        # delegate defaults to normal, review defaults to better
        self.assertEqual(oa_catalog.model_for("kiro-cli:claude", "delegate"), "claude-fixture-normal")
        self.assertEqual(oa_catalog.model_for("kiro-cli:claude", "delegate", tier="better"), "claude-fixture-better")
        self.assertEqual(oa_catalog.model_for("kiro-cli:claude", "review"), "claude-fixture-better")
        self.assertEqual(oa_catalog.model_for("kiro-cli:claude", "review", tier="normal"), "claude-fixture-normal")

        up = oa_argv.build_argv("kiro-cli:claude", "hard task", "delegate", allow_edits=True, tier="better")
        self.assertIn("claude-fixture-better", up)
        down = oa_argv.build_argv("kiro-cli:gpt", "quick check", "review", allow_edits=False, tier="normal")
        self.assertIn("openai-fixture-normal", down)

    def test_tier_and_model_together_exit_2(self):
        rc = oa_commands.main([
            "run", "--purpose", "delegate", "--from", "gemini",
            "--tier", "better", "--model", "gemini-4-neon-medium", "hi",
        ])
        self.assertEqual(rc, 2)

    def test_cmd_run_passes_tier_to_run_one_and_reports_it(self):
        seen = {}

        def fake_run_one(name, prompt, purpose, allow_edits, timeout, cwd, model=None, effort=None, allow_exec=False, tier=None):
            seen["name"] = name
            seen["tier"] = tier
            seen["model"] = model
            return "ok", "done"

        logged = {}

        def fake_log_run(**kw):
            logged.update(kw)

        with (
            unittest.mock.patch.object(oa_state, "read_conf", return_value=["kiro-cli:claude"]),
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake_run_one),
            unittest.mock.patch.object(oa_state, "load_state", return_value={"auth": {}, "last_used": {}, "rate_limit": {}}),
            unittest.mock.patch.object(oa_state, "save_state"),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run", side_effect=fake_log_run),
            unittest.mock.patch.object(oa_telemetry, "_spawn_kiro_langfuse_sync") as mock_sync,
        ):
            import contextlib
            import io
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = oa_commands.main([
                    "run", "--purpose", "delegate", "--from", "gemini",
                    "--cwd", str(_TEST_REPO),
                    "--agent", "kiro-cli:claude", "--tier", "better", "hard task",
                ])
        self.assertEqual(rc, 0)
        self.assertIn("used=kiro-cli:claude tier=better model=claude-fixture-better ", err.getvalue())
        self.assertEqual(seen, {"name": "kiro-cli:claude", "tier": "better", "model": None})
        self.assertEqual(logged.get("model"), "claude-fixture-better")
        mock_sync.assert_called_once()

    def test_spawn_kiro_langfuse_sync_respects_disable_env(self):
        with (
            unittest.mock.patch.dict("os.environ", {"LANGFUSE_DISABLE": "1"}),
            unittest.mock.patch("subprocess.Popen") as mock_popen,
        ):
            oa_telemetry._spawn_kiro_langfuse_sync()
        mock_popen.assert_not_called()


class TestDirectPi(unittest.TestCase):
    def setUp(self):
        # direct:pi is rejected by outsideAgentScopes (2A); patch scope enforcement only
        # in these unit tests covering direct:pi argv/model/quota/hard-limit internals.
        patch = unittest.mock.patch.object(
            oa_commands.agent_scopes,
            "enforce_run_scope",
            side_effect=lambda cwd, cands, *a, **kw: (cands, None),
        )
        patch.start()
        self.addCleanup(patch.stop)

    def test_pi_alias_and_read_only_argv(self):
        self.assertEqual(oa_catalog.resolve_agent('pi'), 'direct:pi')
        for purpose in ('review', 'delegate', 'investigate'):
            argv = oa_argv.build_argv('direct:pi', 'hello', purpose, False, model='anthropic/claude-test')
            self.assertEqual(argv, ['pi', '-p', '--no-session', '--no-mcp', '--no-extensions', '--no-skills', '--no-prompt-templates', '--model', 'anthropic/claude-test', '--tools', 'read,grep,find,ls', '--', 'hello'])
            self.assertIn('read,grep,find,ls', argv)
            self.assertNotIn('bash', ','.join(argv))
        argv = oa_argv.build_argv('direct:pi', 'hello', 'review', False, model='anthropic/claude-test', allow_exec=True)
        self.assertEqual(argv, ['pi', '-p', '--no-session', '--no-mcp', '--no-extensions', '--no-skills', '--no-prompt-templates', '--model', 'anthropic/claude-test', '--tools', 'read,grep,find,ls,bash', '--', 'hello'])
        for prompt in ('/workflow-sync apply', ' \n /workflow-sync apply'):
            self.assertEqual(oa_argv.build_argv('direct:pi', prompt, 'review', False, model='anthropic/claude-test')[-1], 'Task:\n' + prompt)
        with self.assertRaises(ValueError):
            oa_argv.build_argv('direct:pi', 'hello', 'delegate', True, model='anthropic/claude-test')

    def test_pi_default_and_override_report_source_and_log(self):
        import contextlib, io, json, os, tempfile
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, {'HOME': tmp, 'PI_CODING_AGENT_DIR': tmp, 'OUTSIDE_AGENT_DIR': tmp}):
            pathlib.Path(tmp, 'settings.json').write_text(json.dumps({'defaultProvider': 'anthropic', 'defaultModel': 'claude-test'}))
            with (unittest.mock.patch.object(oa_state, 'read_conf', return_value=['direct:pi']),
                  unittest.mock.patch.object(oa_runner, 'precheck', return_value=None),
                  unittest.mock.patch.object(oa_runner, 'run_one', return_value=('ok', 'OK'))):
                for extra, model, fam, source in [([], 'anthropic/claude-test', 'claude', 'settings.json defaultModel (mtime '), (['--model', 'openai/gpt-test'], 'openai/gpt-test', 'openai', '--model')]:
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        rc = oa_commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', '--agent', 'pi', *extra, 'hello'])
                    self.assertEqual(rc, 0, err.getvalue())
                    self.assertIn(f'model={model} family={fam} same_family=false source={source}', err.getvalue())
                    rows = [json.loads(line) for line in pathlib.Path(tmp, 'state/outside-agent-runs.jsonl').read_text().splitlines()]
                    self.assertEqual(rows[-1]['model'], model)
                    self.assertEqual(rows[-1]['same_family'], 'false')
                    self.assertIn(source, rows[-1]['model_source'])

    def test_pi_family_quota_warning_and_order(self):
        import contextlib, io, json, os, tempfile
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, {'HOME': tmp, 'PI_CODING_AGENT_DIR': tmp, 'OUTSIDE_AGENT_DIR': tmp}):
            pathlib.Path(tmp, 'settings.json').write_text(json.dumps({'defaultProvider': 'anthropic', 'defaultModel': 'claude-test'}))
            pathlib.Path(tmp, 'auth.json').write_text(json.dumps({'anthropic': {'type': 'oauth'}}))
            state_dir = pathlib.Path(tmp, 'state'); state_dir.mkdir()
            (state_dir / 'quota-snapshot.json').write_text(json.dumps({'groups': {'claude-sub': {'band': 1, 'bucket': 7, 'usedRatio': .72, 'source': 'estimate', 'at': '2026-12-26T09:46:00+00:00'}}}))
            with (unittest.mock.patch.object(oa_state, 'read_conf', return_value=['direct:pi', 'direct:gpt']),
                  unittest.mock.patch.object(oa_runner, 'precheck', return_value=None),
                  unittest.mock.patch.object(oa_runner, 'run_one', return_value=('ok', 'OK')) as run):
                for purpose in ('review', 'delegate'):
                    self.assertEqual(oa_commands.main(['run', '--purpose', purpose, '--from', 'claude', 'hello']), 0)
                    self.assertEqual(run.call_args.args[0], 'direct:gpt')
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(oa_commands.main(['run', '--purpose', 'review', '--from', 'gemini', '--agent', 'pi', 'hello']), 0)
                self.assertIn('claude-sub at 72% (estimate, 09:46)', err.getvalue())

    def test_pi_status_and_edits_refusal(self):
        import contextlib, io, json, os, tempfile
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, {'HOME': tmp, 'PI_CODING_AGENT_DIR': tmp, 'OUTSIDE_AGENT_DIR': tmp}):
            pathlib.Path(tmp, 'settings.json').write_text(json.dumps({'defaultProvider': 'anthropic', 'defaultModel': 'claude-test'}))
            pathlib.Path(tmp, 'outside-agents.conf').write_text('pi\n')
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(oa_commands.main(['status', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue())['agents'], ['direct:pi'])
            with contextlib.redirect_stderr(err), unittest.mock.patch('shutil.which', return_value='/bin/pi'):
                self.assertEqual(oa_commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', '--agent', 'pi', '--allow-edits', 'hello']), 2)
            self.assertIn('read-only', err.getvalue())

    def test_pi_model_validation(self):
        import os, tempfile
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, {'HOME': tmp, 'PI_CODING_AGENT_DIR': tmp, 'OUTSIDE_AGENT_DIR': tmp}):
            with (unittest.mock.patch.object(oa_state, 'read_conf', return_value=['direct:pi']),
                  unittest.mock.patch.object(oa_runner, 'precheck', return_value=None),
                  unittest.mock.patch.object(oa_runner, 'run_one', return_value=('ok', 'OK'))):
                for model in ('minimax/MiniMax-M3', 'openrouter/moonshotai/kimi-k2.7-code'):
                    with self.subTest(model=model):
                        self.assertEqual(oa_commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', '--agent', 'pi', '--model', model, 'hello']), 0)
                for model in ('-x/y', 'a/-bad', 'a/b c', 'a/../b'):
                    with self.subTest(model=model):
                        self.assertEqual(oa_commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', '--agent', 'pi', '--model=' + model, 'hello']), 2)

    def test_pi_resolved_family_filter_and_status(self):
        import contextlib, io, json, os, tempfile
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, {'HOME': tmp, 'PI_CODING_AGENT_DIR': tmp, 'OUTSIDE_AGENT_DIR': tmp}):
            pathlib.Path(tmp, 'settings.json').write_text(json.dumps({'defaultProvider': 'anthropic', 'defaultModel': 'claude-test'}))
            pathlib.Path(tmp, 'outside-agents.conf').write_text('pi\n')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(oa_commands.main(['status', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue())['families'], ['claude'])
            with unittest.mock.patch.object(oa_runner, 'precheck', return_value=None), unittest.mock.patch.object(oa_runner, 'run_one', return_value=('ok', 'OK')):
                self.assertEqual(oa_commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', '--family', 'claude', 'hello']), 0)
            pathlib.Path(tmp, 'settings.json').unlink()
            self.assertEqual(oa_commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', '--family', 'claude', 'hello']), 2)

    def test_pi_shared_hard_limits(self):
        import json, os, tempfile, limits
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, {'HOME': tmp, 'PI_CODING_AGENT_DIR': tmp, 'OUTSIDE_AGENT_DIR': tmp, 'H2_LIMITS_FILE': tmp + '/limits.json'}):
            pathlib.Path(tmp, 'settings.json').write_text(json.dumps({'defaultProvider': 'anthropic', 'defaultModel': 'claude-test'}))
            pathlib.Path(tmp, 'auth.json').write_text(json.dumps({'anthropic': {'type': 'oauth'}}))
            with (unittest.mock.patch.object(oa_state, 'read_conf', return_value=['direct:pi', 'direct:claude']),
                  unittest.mock.patch.object(oa_runner, 'precheck', return_value=None),
                  unittest.mock.patch.object(oa_runner, 'run_one', return_value=('rate_limit', 'usage limit reached, resets in 2 days')) as run):
                limits.record_text('agent:direct:claude', 'usage limit reached, resets in 2 days', by='test')
                self.assertEqual(oa_commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', 'hello']), 2)
                run.assert_not_called()
                limits.clear(limits.default_path())
                self.assertEqual(oa_commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', 'hello']), 2)
                self.assertEqual([c.args[0] for c in run.call_args_list], ['direct:pi'])
                self.assertIn('group:claude-sub', json.loads(pathlib.Path(tmp, 'limits.json').read_text())['limits'])
                self.assertEqual(oa_commands.main(['reset', 'pi']), 0)
                self.assertNotIn('group:claude-sub', json.loads(pathlib.Path(tmp, 'limits.json').read_text())['limits'])
                limits.record_text('model:anthropic/claude-test', 'rate limit, retry in 5 minutes', by='test')
                self.assertEqual(oa_commands.main(['reset']), 0)
                self.assertNotIn('model:anthropic/claude-test', json.loads(pathlib.Path(tmp, 'limits.json').read_text())['limits'])

    def test_pi_missing_default_precheck(self):
        import os, tempfile
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, {'HOME': tmp, 'PI_CODING_AGENT_DIR': tmp}):
            with unittest.mock.patch('shutil.which', return_value='/bin/pi'):
                self.assertIn('no default model', oa_runner.precheck('direct:pi', dict(os.environ)) or '')


class TestStatusKiroModels(unittest.TestCase):

    def _status(self, conf):
        import contextlib
        import io
        buf = io.StringIO()
        with unittest.mock.patch.object(oa_state, "read_conf", return_value=conf), \
             unittest.mock.patch.object(oa_state, "load_state", return_value={"groups": {}, "auth": {}, "last_used": {}}), \
             unittest.mock.patch.object(oa_commands, "_kiro_models_status", return_value=["models: ok"]) as kiro, \
             unittest.mock.patch("host_local.kiro_mode", return_value="local"), \
             contextlib.redirect_stdout(buf):
            oa_commands.cmd_status(None)
        return buf.getvalue(), kiro

    def test_hosts_without_kiro_agents_do_not_probe_or_report_kiro_models(self):
        out, kiro = self._status(["agy:gemini", "direct:claude"])
        kiro.assert_not_called()
        self.assertNotIn("models:", out)

    def test_hosts_with_a_kiro_agent_still_check_the_model_table(self):
        out, kiro = self._status(["direct:claude", "kiro-gw:claude"])
        kiro.assert_called_once()
        self.assertIn("models: ok", out)


class TestStatusJson(unittest.TestCase):
    """`status --json` tells the Pi extension which agents this host has enabled."""

    def _run(self, conf_text):
        import json, os, subprocess, tempfile
        with tempfile.TemporaryDirectory() as td:
            if conf_text is not None:
                pathlib.Path(td, "outside-agents.conf").write_text(conf_text, encoding="utf-8")
            env = {**os.environ, "OUTSIDE_AGENT_DIR": td, "PI_CODING_AGENT_DIR": td}
            res = subprocess.run(["python3", str(SCRIPT_PATH), "status", "--json"],
                                 text=True, capture_output=True, env=env, timeout=30)
            self.assertEqual(res.returncode, 0, res.stderr)
            return json.loads(res.stdout)

    def test_lists_enabled_agents_with_families_and_runners(self):
        out = self._run("# comment\nagy\nclaude\n")
        self.assertEqual(out["agents"], ["agy:gemini", "direct:claude"])
        self.assertEqual(out["families"], ["claude", "gemini"])
        self.assertEqual(out["runners"], ["agy", "direct"])

    def test_missing_conf_reports_no_agents_and_the_reason(self):
        out = self._run(None)
        self.assertEqual(out["agents"], [])
        self.assertIn("outside-agent.sh init", out["error"])


class TestSharedLimits(unittest.TestCase):
    """Outside agents record and honour usage limits in the shared limits.json."""

    def setUp(self):
        import os
        import tempfile
        self.td = tempfile.TemporaryDirectory()
        self.limits_file = pathlib.Path(self.td.name) / "limits.json"
        _write_test_scope(pathlib.Path(self.td.name), _TEST_REPO)
        self.env = unittest.mock.patch.dict(
            os.environ,
            {
                "H2_LIMITS_FILE": str(self.limits_file),
                "OUTSIDE_AGENT_DIR": self.td.name,
                "PI_CODING_AGENT_DIR": self.td.name,
            },
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.td.cleanup()

    def limits(self):
        import json
        return json.loads(self.limits_file.read_text())["limits"] if self.limits_file.exists() else {}

    def test_bare_429_and_resource_exhausted_are_rate_limits(self):
        self.assertEqual(oa_classify.classify(1, '429 {"type":"error","error":{"type":"rate_limit_error"}}'), "rate_limit")
        self.assertEqual(oa_classify.classify(1, "transport error (ResourceExhausted, HTTP 429): quota will reset after 4m12s"), "rate_limit")
        self.assertEqual(oa_classify.classify(1, "boom"), "error")

    def test_exit_zero_with_a_limit_only_on_stderr_is_a_rate_limit(self):
        self.assertEqual(oa_classify.classify_result(0, "", "Individual quota reached. Resets in 3h."), "rate_limit")
        self.assertEqual(oa_classify.classify_result(0, "", "tool required permission"), "error")
        self.assertEqual(oa_classify.classify_result(0, "answer", ""), "ok")

    def test_exit_zero_with_partial_stdout_and_diagnostic_stderr_is_not_ok(self):
        cls, out = oa_classify._classify_output(
            0,
            "Let me inspect the file first.",
            "Tool write_file auto-denied in plan mode",
            inspect_rc0_stderr=True,
        )
        self.assertEqual(cls, "error")
        self.assertIn("auto-denied", out)
        self.assertIn("Let me inspect", out)

        cls2, out2 = oa_classify._classify_output(
            0,
            "Checking diff...",
            "Individual quota reached. Resets in 2h.",
            inspect_rc0_stderr=True,
        )
        self.assertEqual(cls2, "rate_limit")
        self.assertIn("quota reached", out2.lower())
        self.assertIn("Checking diff", out2)

        cls3, out3 = oa_classify._classify_output(
            0, "Final answer.", "harmless warning", inspect_rc0_stderr=True
        )
        self.assertEqual(cls3, "ok")
        self.assertEqual(out3, "Final answer.")

    def test_exit_zero_with_stdout_ignores_stderr_by_default_for_non_agy_runners(self):
        cls, out = oa_classify._classify_output(
            0,
            "## Review\nNo defects found.",
            "exec: grep quota tests -> Tool write_file auto-denied in plan mode ... PASSED",
        )
        self.assertEqual(cls, "ok")
        self.assertEqual(out, "## Review\nNo defects found.")

        cls2, out2 = oa_classify._classify_output(
            0,
            "## Review\nNo defects found.",
            "exec: git diff -> Individual quota reached. Resets in 2h.",
        )
        self.assertEqual(cls2, "ok")
        self.assertEqual(out2, "## Review\nNo defects found.")

    def test_cmd_run_logs_consistent_family_fallback_for_outside_run_and_attempt(self):
        logged_runs = []
        logged_attempts = []
        with (
            unittest.mock.patch.object(oa_state, "read_conf", return_value=["agy:gemini"]),
            unittest.mock.patch.object(oa_state, "load_state", return_value={"auth": {}, "last_used": {}, "limits": {}}),
            unittest.mock.patch.object(oa_state, "save_state"),
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", return_value=("ok", "LGTM")),
            unittest.mock.patch.object(
                oa_telemetry, "_log_outside_run", side_effect=lambda **kw: logged_runs.append(kw)
            ),
            unittest.mock.patch.object(
                oa_telemetry,
                "_log_attempt",
                side_effect=lambda *args, **kw: logged_attempts.append((args, kw)),
            ),
        ):
            rc = oa_commands.main([
                "run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO),
                "--agent", "agy:gemini", "--model", "custom-alias", "review this",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(logged_runs[-1]["family"], "unknown")
            self.assertEqual(logged_runs[-1]["same_family"], "unknown")
            self.assertEqual(logged_attempts[-1][1]["model"], "custom-alias")

            logged_runs.clear()
            with unittest.mock.patch.object(oa_commands, "model_for", return_value="claude-opus-5.5"):
                rc2 = oa_commands.main([
                    "run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO),
                    "--agent", "agy:gemini", "review this",
                ])
            self.assertEqual(rc2, 0)
            self.assertEqual(logged_runs[-1]["family"], "claude")
            self.assertEqual(logged_runs[-1]["model"], "claude-opus-5.5")

    def test_shared_model_family_vectors(self):
        import json
        cases = json.loads((SCRIPT_PATH.parent.parent / "extensions/lib/model-family.cases.json").read_text())
        for model, family in cases:
            with self.subTest(model=model):
                self.assertEqual(oa_catalog.model_family(model), {"gpt": "openai", "other": "unknown"}.get(family, family))

    def test_model_family_recognizes_claude_short_aliases(self):
        for alias in ("opus", "sonnet", "haiku"):
            self.assertEqual(oa_catalog.model_family(alias), "claude")
        self.assertEqual(oa_catalog.model_family("claude-opus-5.5"), "claude")
        self.assertEqual(oa_catalog.model_family("gpt-5.6-terra"), "openai")
        self.assertEqual(oa_catalog.model_family("gemini-4-neon-medium"), "gemini")
        self.assertEqual(oa_catalog.model_family("custom-unknown-model"), "unknown")

    def test_log_attempt_falls_back_to_kind_family_when_model_family_unknown(self):
        import json
        with unittest.mock.patch.object(oa_telemetry, "runtime_dir", return_value=pathlib.Path(self.td.name)):
            oa_telemetry._log_attempt(
                name="direct:claude",
                purpose="review",
                caller_family="gemini",
                result="ok",
                duration_ms=100,
                cwd=None,
                model="custom-alias",
            )
            log_path = pathlib.Path(self.td.name) / "state" / "outside-agent-runs.jsonl"
            row = json.loads(log_path.read_text(encoding="utf-8").strip())
            self.assertEqual(row["family"], "claude")
            self.assertEqual(row["model"], "custom-alias")

    def test_precheck_skips_agy_trusted_when_review_allow_exec(self):
        with (
            unittest.mock.patch.object(oa_runner, "_agy_trusted", return_value=False) as mock_trusted,
            unittest.mock.patch.object(oa_runner, "sandbox_available", return_value=True),
            unittest.mock.patch("shutil.which", return_value="/usr/local/bin/agy"),
        ):
            self.assertIsNone(
                oa_runner.precheck("agy:gemini", {}, purpose="review", allow_exec=True, cwd="/tmp/untrusted")
            )
            mock_trusted.assert_not_called()

            # Without allow_exec, trust check is still enforced.
            why = oa_runner.precheck("agy:gemini", {}, purpose="review", allow_exec=False, cwd="/tmp/untrusted")
            self.assertIn("trustedWorkspaces", why or "")

            # delegate with allow_exec=True does not get sandbox-exec, so trust check is still enforced.
            why_del = oa_runner.precheck("agy:gemini", {}, purpose="delegate", allow_exec=True, cwd="/tmp/untrusted")
            self.assertIn("trustedWorkspaces", why_del or "")

        with (
            unittest.mock.patch.object(oa_runner, "_agy_trusted", return_value=False),
            unittest.mock.patch.object(oa_runner, "sandbox_available", return_value=False),
        ):
            why_no_sb = oa_runner.precheck("agy:gemini", {}, purpose="review", allow_exec=True, cwd="/tmp/untrusted")
            self.assertIn("sandbox-exec", why_no_sb or "")

    def test_order_skips_agents_whose_quota_is_limited(self):
        conf = ["direct:gpt", "agy:gemini", "direct:claude"]
        now = datetime(2026, 12, 16, 2, 0, 0, tzinfo=timezone.utc)
        order, skipped = oa_state.order_candidates(conf, {}, now, "review", "gemini", blocked={"direct:gpt": "2026-12-16T05:00:00+00:00"})
        self.assertNotIn("direct:gpt", order)
        self.assertEqual(skipped[0][0], "direct:gpt")
        self.assertIn("2026-12-16", skipped[0][1])

    def run_with(self, results, caller="claude"):
        calls = []

        def fake_run_one(name, *args, **kw):
            calls.append(name)
            return results[name]

        with (
            unittest.mock.patch.object(oa_state, "read_conf", return_value=list(results)),
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake_run_one),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
            unittest.mock.patch.object(oa_telemetry, "_spawn_kiro_langfuse_sync"),
        ):
            rc = oa_commands.main(["run", "--purpose", "review", "--from", caller, "--cwd", str(_TEST_REPO), "x"])
        return rc, calls

    def test_an_exhausted_plan_is_recorded_for_its_quota_group_and_the_next_agent_runs(self):
        rc, calls = self.run_with({
            "direct:gpt": ("rate_limit", "You've hit your usage limit. Try again in 2 days 3 hours."),
            "agy:gemini": ("ok", "fine"),
        })
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["direct:gpt", "agy:gemini"])
        entry = self.limits()["group:chatgpt-sub"]
        n = datetime.fromisoformat(entry["n"])
        until = datetime.fromisoformat(entry["until"])
        self.assertAlmostEqual((n - datetime.now(timezone.utc)).total_seconds(), (2 * 24 + 3) * 3600, delta=120)
        self.assertTrue(0 <= (until - n).total_seconds() <= 600)

    def test_a_limited_agent_is_skipped_on_the_next_run(self):
        self.run_with({"direct:gpt": ("rate_limit", "You've hit your usage limit."), "agy:gemini": ("ok", "fine")})
        rc, calls = self.run_with({"direct:gpt": ("ok", "unused"), "agy:gemini": ("ok", "fine")})
        self.assertEqual(calls, ["agy:gemini"])

    def test_old_transport_groups_migrate_to_the_shared_file(self):
        import json
        future = "2099-01-01T00:00:00+00:00"
        oa_state.state_path().parent.mkdir(parents=True, exist_ok=True)
        oa_state.state_path().write_text(json.dumps({"groups": {"kiro-cli": {"until": future, "by": "kiro-cli:claude"}}, "auth": {}, "last_used": {}}))
        oa_state.load_state()
        self.assertIn("group:kiro", self.limits())
        self.assertNotIn("groups", json.loads(oa_state.state_path().read_text()))

    def test_an_unparseable_limit_blocks_only_that_agent_briefly(self):
        with unittest.mock.patch("host_local.kiro_mode", return_value="local"):
            rc, calls = self.run_with({"kiro-gw:claude": ("rate_limit", "Request limit reached"), "agy:gemini": ("ok", "fine")}, caller="gemini")
        self.assertEqual(calls, ["kiro-gw:claude", "agy:gemini"])
        lim = self.limits()
        self.assertNotIn("group:kiro", lim)
        entry = lim["agent:kiro-gw:claude"]
        wait = (datetime.fromisoformat(entry["n"]) - datetime.now(timezone.utc)).total_seconds()
        self.assertLess(wait, 20 * 60)

    def test_earliest_reset_compares_instants(self):
        with unittest.mock.patch.object(oa_state, "_blocked", return_value={
            "a": "2026-12-19T07:05:53-08:00", "b": "2026-12-19T22:05:53+08:00"}):
            self.assertEqual(oa_state._earliest_reset(["a", "b"]), "2026-12-19T22:05:53+08:00")

    def test_bare_reset_keeps_pi_only_limits(self):
        now = datetime.now(timezone.utc)
        import limits as q
        q.record(self.limits_file, "group:anthropic-api", now + timedelta(hours=1), "exhausted", "r", "s", "b", now=now)
        q.record(self.limits_file, "model:anthropic/x", now + timedelta(hours=1), "burst", "r", "s", "b", now=now)
        q.record(self.limits_file, "group:kiro", now + timedelta(hours=1), "exhausted", "r", "s", "b", now=now)
        q.record(self.limits_file, "agent:agy:gemini", now + timedelta(hours=1), "burst", "r", "s", "b", now=now)
        self.assertEqual(oa_commands.main(["reset"]), 0)
        self.assertEqual(sorted(self.limits()), ["group:anthropic-api", "model:anthropic/x"])

    def test_reset_clears_an_agents_limits(self):
        self.run_with({"direct:gpt": ("rate_limit", "You've hit your usage limit."), "agy:gemini": ("ok", "fine")})
        self.assertIn("group:chatgpt-sub", self.limits())
        self.assertEqual(oa_commands.main(["reset", "direct:gpt"]), 0)
        self.assertNotIn("group:chatgpt-sub", self.limits())

    def test_status_json_lists_limited_agents(self):
        import contextlib, io, json
        self.run_with({"direct:gpt": ("rate_limit", "You've hit your usage limit."), "agy:gemini": ("ok", "fine")})
        buf = io.StringIO()
        with unittest.mock.patch.object(oa_state, "read_conf", return_value=["direct:gpt", "agy:gemini"]), contextlib.redirect_stdout(buf):
            oa_commands.main(["status", "--json"])
        out = json.loads(buf.getvalue())
        self.assertIn("direct:gpt", out["limited"])
        self.assertNotIn("agy:gemini", out["limited"])

    def test_concurrent_state_updates_preserve_all_keys(self):
        import concurrent.futures
        from datetime import datetime, timedelta, timezone

        until = datetime.now(timezone.utc) + timedelta(hours=1)
        agents = [f"agent-{i}" for i in range(12)]

        def worker(name: str) -> None:
            oa_state.record_auth(name, until)
            oa_state.update_state(lambda d: d["last_used"].__setitem__(name, until.isoformat()))

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(worker, agents))

        final = oa_state.load_state()
        for name in agents:
            self.assertIn(name, final["auth"], f"lost auth update for {name}")
            self.assertIn(name, final["last_used"], f"lost last_used update for {name}")

    def test_contradictory_agent_and_runner_kiro_acp_is_rejected(self):
        with (
            unittest.mock.patch.object(oa_state, "read_conf", return_value=["direct:claude", "agy:gemini"]),
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", return_value=("ok", "should not run")) as mock_run,
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
        ):
            rc = oa_commands.main([
                "run", "--purpose", "review", "--from", "gemini",
                "--agent", "direct:claude", "--runner", "kiro-acp", "review diff",
            ])
        self.assertEqual(rc, 2)
        mock_run.assert_not_called()

    def test_explicit_model_is_checked_against_family_and_used_for_ordering(self):
        captured_families = {}

        def fake_order(conf, loaded, now, purpose, from_, **kw):
            captured_families.clear()
            captured_families.update(kw.get("families") or {})
            return list(conf), []

        with (
            unittest.mock.patch.object(oa_state, "read_conf", return_value=["agy:gemini", "direct:claude"]),
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", return_value=("ok", "LGTM")) as mock_run,
            unittest.mock.patch.object(oa_commands, "order_candidates", side_effect=fake_order),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
        ):
            # Mismatch: agy:gemini running Claude model with --family gemini -> exit 2
            rc_bad = oa_commands.main([
                "run", "--purpose", "review", "--from", "openai",
                "--agent", "agy:gemini", "--model", "claude-opus-5-5", "--family", "gemini", "review",
            ])
            self.assertEqual(rc_bad, 2)
            mock_run.assert_not_called()

            # Unknown model family with --family -> exit 2
            rc_unk = oa_commands.main([
                "run", "--purpose", "review", "--from", "openai",
                "--agent", "agy:gemini", "--model", "custom-mystery-1", "--family", "gemini", "review",
            ])
            self.assertEqual(rc_unk, 2)
            mock_run.assert_not_called()

            # Matching explicit model family -> runs and passes claude override to order_candidates
            rc_ok = oa_commands.main([
                "run", "--purpose", "review", "--from", "openai", "--cwd", str(_TEST_REPO),
                "--agent", "agy:gemini", "--model", "claude-opus-5-5", "--family", "claude", "review",
            ])
            self.assertEqual(rc_ok, 0)
            self.assertEqual(captured_families.get("agy:gemini"), "claude")

            # Bare --model (targets agy:gemini) checked against --family
            rc_bare_bad = oa_commands.main([
                "run", "--purpose", "review", "--from", "openai", "--cwd", str(_TEST_REPO),
                "--model", "claude-opus-5-5", "--family", "gemini", "review",
            ])
            self.assertEqual(rc_bare_bad, 2)
            rc_bare_ok = oa_commands.main([
                "run", "--purpose", "review", "--from", "openai", "--cwd", str(_TEST_REPO),
                "--model", "claude-opus-5-5", "--family", "claude", "review",
            ])
            self.assertEqual(rc_bare_ok, 0)

    def test_explicit_model_with_runner_and_family_excludes_incompatible_single_family_harnesses(self):
        launched: list[str] = []

        def fake_run(name, *args, **kw):
            launched.append(name)
            return ("ok", "LGTM")

        with (
            unittest.mock.patch.object(oa_state, "read_conf", return_value=["direct:gpt", "direct:claude"]),
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake_run),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
        ):
            rc1 = oa_commands.main([
                "run", "--purpose", "review", "--from", "gemini", "--cwd", str(_TEST_REPO),
                "--runner", "direct", "--model", "claude-opus-5-5", "--family", "claude", "review",
            ])
            self.assertEqual(rc1, 0)
            self.assertEqual(launched, ["direct:claude"])

            launched.clear()
            rc2 = oa_commands.main([
                "run", "--purpose", "review", "--from", "gemini", "--cwd", str(_TEST_REPO),
                "--runner", "direct", "--model", "gpt-6", "--family", "gpt", "review",
            ])
            self.assertEqual(rc2, 0)
            self.assertEqual(launched, ["direct:gpt"])

            launched.clear()
            rc3 = oa_commands.main([
                "run", "--purpose", "review", "--from", "gemini", "--cwd", str(_TEST_REPO),
                "--agent", "direct:gpt", "--model", "claude-opus-5-5", "--family", "claude", "review",
            ])
            self.assertEqual(rc3, 2)
            self.assertEqual(launched, [])

            # Without --family, explicit --model must NOT relabel single-family harnesses in order_candidates.
            launched.clear()
            rc4 = oa_commands.main([
                "run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO),
                "--runner", "direct", "--model", "gemini-2.5-pro", "review",
            ])
            self.assertEqual(rc4, 0)
            self.assertEqual(launched, ["direct:gpt"])

    def test_used_line_and_telemetry_disclose_family_same_family_and_from_unknown(self):
        import contextlib, io
        logged_runs: list[dict] = []

        def run_case(argv, conf, pi_mod=("anthropic/claude-opus-5-5", "settings.json defaultModel (mtime 2026-12-30 21:00)")):
            err = io.StringIO()
            out = io.StringIO()
            with (
                unittest.mock.patch.object(oa_state, "read_conf", return_value=conf),
                unittest.mock.patch.object(oa_commands, "pi_model", return_value=pi_mod),
                unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
                unittest.mock.patch.object(oa_runner, "run_one", return_value=("ok", "LGTM")),
                unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
                unittest.mock.patch.object(oa_telemetry, "_log_outside_run", side_effect=lambda **kw: logged_runs.append(kw)),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                rc = oa_commands.main(argv)
            return rc, err.getvalue()

        # direct:pi running Claude when caller is claude -> same_family=true, placed before source= and skipped=
        with unittest.mock.patch.object(
            oa_commands.agent_scopes,
            "enforce_run_scope",
            side_effect=lambda cwd, cands, *a, **kw: (cands, None),
        ):
            rc1, err1 = run_case(
                ["run", "--purpose", "review", "--from", "claude", "--agent", "direct:pi", "review"],
                ["direct:pi"],
            )
        self.assertEqual(rc1, 0)
        self.assertIn("family=claude same_family=true source=settings.json", err1)
        self.assertEqual(logged_runs[-1]["same_family"], "true")
        self.assertEqual(logged_runs[-1]["independent"], True)

        # Cross-family run -> same_family=false
        rc2, err2 = run_case(
            ["run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO), "--agent", "agy:gemini", "review"],
            ["agy:gemini"],
        )
        self.assertEqual(rc2, 0)
        self.assertIn("family=gemini same_family=false skipped=-", err2)
        self.assertEqual(logged_runs[-1]["same_family"], "false")

        # --from unknown -> accepted and same_family=unknown
        rc3, err3 = run_case(
            ["run", "--purpose", "review", "--from", "unknown", "--cwd", str(_TEST_REPO), "--agent", "direct:claude", "review"],
            ["direct:claude"],
        )
        self.assertEqual(rc3, 0)
        self.assertIn("family=claude same_family=unknown skipped=-", err3)
        self.assertEqual(logged_runs[-1]["same_family"], "unknown")

        # Shared-quota skip logs resolved_model so agy:gemini keeps its classifiable family
        attempts: list[tuple[tuple, dict]] = []
        with (
            unittest.mock.patch.object(
                oa_commands.agent_scopes,
                "enforce_run_scope",
                side_effect=lambda cwd, cands, *a, **kw: (cands, None),
            ),
            unittest.mock.patch.object(oa_state, "read_conf", return_value=["direct:pi", "agy:gemini"]),
            unittest.mock.patch.object(oa_commands, "pi_model", return_value=("antigravity/gemini-4-neon", "settings.json")),
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", return_value=("rate_limit", "You've hit your usage limit. Try again in 2 days.")),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt", side_effect=lambda *a, **kw: attempts.append((a, kw))),
        ):
            rc4 = oa_commands.main(["run", "--purpose", "review", "--from", "claude", "review"])
        self.assertEqual(rc4, 2)
        skip_calls = [kw for a, kw in attempts if a[0] == "agy:gemini" and a[3] == "skipped"]
        self.assertEqual(len(skip_calls), 1)
        self.assertIsNotNone(skip_calls[0].get("model"))
        self.assertEqual(oa_catalog.model_family(skip_calls[0]["model"]), "gemini")

    def test_configured_tier_model_drives_family_filter_and_ordering_for_multi_family_agy(self):
        launched: list[str] = []

        def fake_run(name, *args, **kw):
            launched.append(name)
            return ("ok", "LGTM")

        with (
            unittest.mock.patch.object(oa_state, "read_conf", return_value=["agy:gemini", "direct:gpt"]),
            unittest.mock.patch.object(
                oa_commands,
                "model_for",
                side_effect=lambda name, purpose, tier=None: "claude-opus-5.5" if name == "agy:gemini" else "gpt-6.1-sol",
            ),
            unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
            unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake_run),
            unittest.mock.patch.object(oa_telemetry, "_log_attempt"),
            unittest.mock.patch.object(oa_telemetry, "_log_outside_run"),
        ):
            # agy:gemini configured as Claude must be excluded by --family gemini
            rc_gem = oa_commands.main([
                "run", "--purpose", "review", "--from", "openai", "--cwd", str(_TEST_REPO),
                "--agent", "agy:gemini", "--family", "gemini", "--tier", "better", "review",
            ])
            self.assertEqual(rc_gem, 2)
            self.assertEqual(launched, [])

            # ...and matched by --family claude
            rc_cl = oa_commands.main([
                "run", "--purpose", "review", "--from", "openai", "--cwd", str(_TEST_REPO),
                "--agent", "agy:gemini", "--family", "claude", "--tier", "better", "review",
            ])
            self.assertEqual(rc_cl, 0)
            self.assertEqual(launched, ["agy:gemini"])

            # Without --agent, a Claude caller should prefer direct:gpt over agy:gemini (which resolves to Claude)
            launched.clear()
            rc_order = oa_commands.main([
                "run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO), "review",
            ])
            self.assertEqual(rc_order, 0)
            self.assertEqual(launched, ["direct:gpt"])

    def test_prompt_file_reads_prompt_literally_and_rejects_invalid_combinations(self):
        import contextlib
        import io
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            pfile = pathlib.Path(tmp) / "prompt.txt"
            literal_prompt = 'Review `$(echo pwned)` and "quotes" literally.'
            pfile.write_text(literal_prompt, encoding="utf-8")

            seen: list[str] = []
            def fake_run_one(name, prompt, *args, **kwargs):
                seen.append(prompt)
                return ("ok", "LGTM")

            out = io.StringIO()
            with (
                unittest.mock.patch.object(oa_state, "read_conf", return_value=["agy:gemini"]),
                unittest.mock.patch.object(oa_runner, "precheck", return_value=None),
                unittest.mock.patch.object(oa_runner, "run_one", side_effect=fake_run_one),
                contextlib.redirect_stdout(out),
            ):
                rc = oa_commands.main(["run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO), "--prompt-file", str(pfile)])
                rc_dash = oa_commands.main(["run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO), "--", "--leading-dash prompt"])
            self.assertEqual(rc, 0)
            self.assertEqual(rc_dash, 0)
            self.assertEqual(seen, [literal_prompt, "--leading-dash prompt"])

            # Reject passing both --prompt-file and positional prompt (including empty --prompt-file)
            self.assertEqual(
                oa_commands.main(["run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO), "--prompt-file", str(pfile), "inline"]),
                2,
            )
            self.assertEqual(
                oa_commands.main(["run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO), "--prompt-file", "", "inline"]),
                2,
            )
            self.assertEqual(
                oa_commands.main(["run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO), "--prompt-file", ""]),
                2,
            )
            # Reject passing neither
            self.assertEqual(
                oa_commands.main(["run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO)]),
                2,
            )
            # Reject missing file
            self.assertEqual(
                oa_commands.main(["run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO), "--prompt-file", str(pathlib.Path(tmp) / "missing.txt")]),
                2,
            )
            # Reject empty/whitespace file
            empty_file = pathlib.Path(tmp) / "empty.txt"
            empty_file.write_text("   \n", encoding="utf-8")
            self.assertEqual(
                oa_commands.main(["run", "--purpose", "review", "--from", "claude", "--cwd", str(_TEST_REPO), "--prompt-file", str(empty_file)]),
                2,
            )


if __name__ == "__main__":
    unittest.main()
