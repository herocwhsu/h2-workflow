#!/usr/bin/env python3
from __future__ import annotations

import pathlib
import json
import os
import tempfile
from unittest.mock import patch
import subprocess
import sys
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from host_sync.doctor import diagnose, format_report  # noqa: E402


class TestDoctor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agent = pathlib.Path(self.tmp.name) / 'agent'
        self.agent.mkdir()
        env = patch.dict(os.environ, {'HOME': self.tmp.name, 'PI_CODING_AGENT_DIR': str(self.agent)})
        env.start()
        self.addCleanup(env.stop)

    def test_equivalent_git_sources_and_home_local_roots(self):
        from host_sync.packages import installed_workflow_roots
        root = self.agent / 'git/github.com/herocwhsu/h2-workflow'
        root.mkdir(parents=True)
        local = pathlib.Path(self.tmp.name) / 'local'
        local.mkdir()
        (local / 'package.json').write_text(json.dumps({'name': 'h2-workflow'}))
        specs = ['git:github.com/herocwhsu/h2-workflow.git@main', 'https://github.com/herocwhsu/h2-workflow', 'git@github.com:herocwhsu/h2-workflow.git@main', 'ssh://git@github.com/herocwhsu/h2-workflow@main', '~/local']
        (self.agent / 'settings.json').write_text(json.dumps({'packages': specs}))
        self.assertEqual(installed_workflow_roots(self.agent), [root.resolve()] * 4 + [local.resolve()])
        root.rmdir()
        self.assertEqual(installed_workflow_roots(self.agent), [local.resolve()])

    def test_git_sources_with_schemes_and_slash_refs(self):
        from host_sync.packages import installed_workflow_roots
        root = self.agent / 'git/github.com/herocwhsu/h2-workflow'
        root.mkdir(parents=True)
        for prefix in ('git:github.com/', 'https://github.com/', 'git@github.com:', 'ssh://git@github.com/', 'git:https://github.com/', 'git:ssh://git@github.com/'):
            for suffix in ('', '.git', '@feature/review', '.git@feature/review'):
                spec = prefix + 'herocwhsu/h2-workflow' + suffix
                with self.subTest(spec=spec):
                    (self.agent / 'settings.json').write_text(json.dumps({'packages': [spec]}))
                    self.assertEqual(installed_workflow_roots(self.agent), [root.resolve()])

    def test_kiro_mode_honors_state_file_override(self):
        state = pathlib.Path(self.tmp.name) / 'gateway.state'
        state.touch()
        with patch.dict(os.environ, {'KIRO_GATEWAY_STATE_FILE': str(state)}):
            checks = diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0), agent_dir=self.agent)
            self.assertEqual(next(c.detail for c in checks if c.name == 'kiro mode'), 'local')
            (self.agent / 'host-local.json').write_text(json.dumps({'kiroGateway': {'mode': 'none'}}))
            checks = diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0), agent_dir=self.agent)
            self.assertEqual(next(c.detail for c in checks if c.name == 'kiro mode'), 'none')

    def test_host_configuration_and_package_diagnostics(self):
        local = pathlib.Path(self.tmp.name) / 'local'
        local.mkdir()
        (local / 'package.json').write_text(json.dumps({'name': 'h2-workflow'}))
        (self.agent / 'git/github.com/herocwhsu/h2-workflow').mkdir(parents=True)
        (self.agent / 'settings.json').write_text(json.dumps({'packages': ['git:github.com/herocwhsu/h2-workflow', str(local)]}))
        (self.agent / 'host-local.json').write_text(json.dumps({'schemaVersion': 2, 'outsideAgents': [], 'kiroGateway': {'mode': 'none'}}))
        (self.agent / 'h2-workflow-sync-state.json').write_text(json.dumps({'repoDir': str(local)}))
        report = format_report(diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0)))
        self.assertIn('schemaVersion', report)
        self.assertIn('host-local.json', report)
        self.assertIn('none', report)
        self.assertIn('FAIL', report)
        self.assertIn('WARN', report)

    def test_v1_host_local_is_a_warning_with_migration_hint(self):
        (self.agent / 'host-local.json').write_text(json.dumps({'profiles': ['private']}))
        checks = diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0))
        host_local = next(c for c in checks if c.name == 'host-local')
        self.assertTrue(host_local.ok)
        self.assertEqual(host_local.severity, 'WARN')
        self.assertIn('init --migrate', host_local.detail)

    def test_invalid_host_local_is_reported(self):
        (self.agent / 'host-local.json').write_text('{')
        report = format_report(diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0)))
        self.assertIn('FAIL', report)
        self.assertIn('outside-agents.conf', report)

    def test_reports_each_missing_tool_with_what_needs_it(self) -> None:
        present = {"gitleaks", "node", "sandbox-exec"}
        checks = diagnose(which=lambda name: f"/bin/{name}" if name in present else None, platform="darwin",
                          repo_dir=pathlib.Path("/nonexistent"), node_version=lambda: (24, 0, 0))
        by_name = {c.name: c for c in checks}
        self.assertTrue(by_name["gitleaks"].ok)
        self.assertFalse(by_name["semgrep"].ok)
        self.assertIn("semgrep-runner", by_name["semgrep"].needed_by)
        self.assertFalse(by_name["shellcheck"].ok)
        self.assertTrue(by_name["sandbox"].ok)
        report = format_report(checks)
        self.assertIn("MISSING  semgrep", report)
        self.assertIn("ok       gitleaks", report)

    def test_node_older_than_24_is_missing(self) -> None:
        def node(version: tuple[int, int, int]):
            checks = diagnose(which=lambda name: f"/bin/{name}", platform="darwin", node_version=lambda: version)
            return next(c for c in checks if c.name == "node")

        self.assertFalse(node((22, 22, 2)).ok)
        self.assertIn("24", node((22, 22, 2)).detail)
        self.assertTrue(node((24, 24, 0)).ok)
        self.assertTrue(node((25, 0, 0)).ok)

    def test_node_missing_is_reported_without_probing_a_version(self) -> None:
        checks = diagnose(which=lambda name: None if name == "node" else f"/bin/{name}", platform="darwin",
                          node_version=lambda: self.fail("must not probe a missing node"))
        self.assertFalse(next(c for c in checks if c.name == "node").ok)

    def test_tsc_in_the_checkout_counts(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tsc = pathlib.Path(td) / "node_modules" / ".bin" / "tsc"
            tsc.parent.mkdir(parents=True)
            tsc.write_text("")
            checks = diagnose(which=lambda name: None, platform="darwin", repo_dir=pathlib.Path(td),
                              node_version=lambda: (24, 0, 0))
            self.assertTrue(next(c for c in checks if c.name == "tsc").ok)

    def test_sandbox_is_missing_off_macos(self) -> None:
        checks = diagnose(which=lambda name: f"/bin/{name}", platform="linux", node_version=lambda: (24, 0, 0))
        sandbox = next(c for c in checks if c.name == "sandbox")
        self.assertFalse(sandbox.ok)
        self.assertIn("macOS", sandbox.detail)

    def test_cli_exits_nonzero_only_when_something_is_missing(self) -> None:
        res = subprocess.run([sys.executable, str(SCRIPTS / "sync-host.py"), "--doctor"], text=True, capture_output=True)
        self.assertIn(res.returncode, (0, 1), res.stderr)
        self.assertEqual(res.returncode == 1, "MISSING" in res.stdout, res.stdout)

    def test_doctor_validates_outside_agent_scopes_schema_and_warns_on_missing_repos(self) -> None:
        # Absent outsideAgentScopes -> WARN (ok=True)
        (self.agent / 'host-local.json').write_text(json.dumps({'schemaVersion': 2, 'outsideAgents': ['direct:claude']}))
        checks = diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0), agent_dir=self.agent)
        scope_check = next(c for c in checks if c.name == 'outsideAgentScopes')
        self.assertTrue(scope_check.ok)
        self.assertEqual(scope_check.severity, 'WARN')

        # Invalid schema (direct:pi disallowed) -> FAIL (ok=False)
        (self.agent / 'host-local.json').write_text(json.dumps({
            'schemaVersion': 2,
            'outsideAgents': ['direct:claude'],
            'outsideAgentScopes': [{'repo': '/tmp/any', 'agents': ['direct:pi']}],
        }))
        checks = diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0), agent_dir=self.agent)
        scope_check = next(c for c in checks if c.name == 'outsideAgentScopes')
        self.assertFalse(scope_check.ok)
        self.assertEqual(scope_check.severity, 'FAIL')
        self.assertIn('direct:pi', scope_check.detail)

        # Valid schema with missing repo path -> WARN (ok=True)
        missing_repo = str(pathlib.Path(self.tmp.name) / 'gone-repo')
        (self.agent / 'host-local.json').write_text(json.dumps({
            'schemaVersion': 2,
            'outsideAgents': ['direct:claude'],
            'outsideAgentScopes': [{'repo': missing_repo, 'agents': ['direct:claude']}],
        }))
        checks = diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0), agent_dir=self.agent)
        scope_check = next(c for c in checks if c.name == 'outsideAgentScopes')
        self.assertTrue(scope_check.ok)
        self.assertEqual(scope_check.severity, 'WARN')
        self.assertIn('gone-repo', scope_check.detail)

        # Valid schema with existing git repo -> ok (no WARN/FAIL)
        live_repo = pathlib.Path(self.tmp.name) / 'live-repo'
        live_repo.mkdir()
        git_env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        subprocess.run(['git', 'init', '-q', str(live_repo)], check=True, env=git_env)
        (self.agent / 'host-local.json').write_text(json.dumps({
            'schemaVersion': 2,
            'outsideAgents': ['direct:claude'],
            'outsideAgentScopes': [{'repo': str(live_repo), 'agents': ['direct:claude']}],
        }))
        checks = diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0), agent_dir=self.agent)
        scope_check = next(c for c in checks if c.name == 'outsideAgentScopes')
        self.assertTrue(scope_check.ok)
        self.assertEqual(scope_check.severity, '')

        # Valid JSON with invalid outsideAgents and absent outsideAgentScopes -> host-local FAIL, outsideAgentScopes WARN (not FAIL)
        (self.agent / 'host-local.json').write_text(
            json.dumps({'schemaVersion': 2, 'outsideAgents': ['nonexistent']}),
            encoding='utf-8',
        )
        by_name = {
            c.name: c
            for c in diagnose(which=lambda name: '/bin/' + name, platform='darwin', node_version=lambda: (24, 0, 0), agent_dir=self.agent)
        }
        self.assertFalse(by_name['host-local'].ok)
        self.assertTrue(by_name['outsideAgentScopes'].ok)
        self.assertEqual(by_name['outsideAgentScopes'].severity, 'WARN')


if __name__ == "__main__":
    unittest.main()
