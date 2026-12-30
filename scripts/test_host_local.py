import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from outside_agents import commands, state


class HostLocalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {'PI_CODING_AGENT_DIR': str(self.root), 'OUTSIDE_AGENT_DIR': str(self.root), 'H2_LIMITS_FILE': str(self.root / 'limits.json')})
        env.start()
        self.addCleanup(env.stop)
        self.path = self.root / 'host-local.json'

    def put(self, value):
        self.path.write_text(json.dumps(value))

    def status(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(commands.main(['status', '--json']), 0)
        return json.loads(buf.getvalue())

    def test_invalid_outside_agents_report_errors_and_doctor_warns_invalid_harness(self):
        from host_sync.doctor import diagnose
        for value in (None, 'bad', ['unknown'], [3]):
            with self.subTest(value=value):
                self.put({'schemaVersion': 2, 'outsideAgents': value})
                self.assertIn('outsideAgents', self.status()['error'])
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', 'task']), 2)
                self.assertIn('outside', err.getvalue())
                check = next(c for c in diagnose(agent_dir=self.root) if c.name == 'host-local')
                self.assertFalse(check.ok)
        self.put({'schemaVersion': 2, 'outsideAgents': ['agy', 'agy:gemini'], 'harnesses': {'claude': 'no'}})
        self.assertEqual(self.status()['agents'], ['agy:gemini'])
        check = next(c for c in diagnose(agent_dir=self.root) if c.name == 'host-local')
        self.assertEqual(check.severity, 'WARN')

    def test_gateway_state_override(self):
        import host_local
        custom = self.root / 'custom.state'
        custom.touch()
        with patch.dict(os.environ, {'KIRO_GATEWAY_STATE_FILE': str(custom)}):
            self.assertEqual(host_local.kiro_mode(), 'local')

    def test_reader_defaults_and_preservation(self):
        import host_local
        self.assertEqual(host_local.load(), {})
        self.assertTrue(host_local.allowed_harness('claude'))
        self.assertIsNone(host_local.outside_agents())
        self.assertEqual(host_local.kiro_mode(), 'none')
        (self.root / 'kiro-gateway.state').touch()
        self.assertEqual(host_local.kiro_mode(), 'local')
        self.put({'profiles': ['work'], 'quota': {'x': 1}, 'unknown': 3, 'harnesses': {'claude': False}, 'kiroGateway': {'mode': 'none'}})
        self.assertFalse(host_local.allowed_harness('claude'))
        self.assertEqual(host_local.kiro_mode(), 'none')
        host_local.save(lambda d: d.update({'outsideAgents': []}))
        self.assertEqual(host_local.load()['unknown'], 3)
        self.assertEqual(host_local.load()['profiles'], ['work'])
        self.assertEqual(host_local.load()['quota'], {'x': 1})
        self.path.write_text('{')
        self.assertEqual(host_local.load(), {})
        self.assertTrue(host_local.warning)

    def test_save_refuses_to_overwrite_a_corrupt_file(self):
        import host_local
        self.path.write_text('{"profiles": ["work"],')
        with self.assertRaises(ValueError):
            host_local.save(lambda d: d.update({'outsideAgents': []}))
        self.assertEqual(self.path.read_text(), '{"profiles": ["work"],')

    def test_concurrent_saves_preserve_both_updates(self):
        code = "import host_local, sys, time; host_local.save(lambda d: (time.sleep(.3), d.update({sys.argv[1]: True})))"
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent), HOME=str(self.root))
        processes = [subprocess.Popen([sys.executable, '-c', code, key], env=env) for key in ('one', 'two')]
        self.assertEqual([p.wait() for p in processes], [0, 0])
        self.assertEqual(json.loads(self.path.read_text()), {'one': True, 'two': True})

    def test_profile_write_preserves_corrupt_file(self):
        from host_sync.profiles import write_host_profiles
        self.path.write_text('{')
        warnings = []
        result, _ = write_host_profiles(self.root, ['work'], {'work'}, True, warnings)
        self.assertEqual(result, 'skipped')
        self.assertTrue(warnings)
        self.assertEqual(self.path.read_text(), '{')

    def test_source_and_filtered_status_json(self):
        (self.root / 'outside-agents.conf').write_text('agy\nclaude\n')
        out = self.status()
        self.assertEqual(out['source'], 'outside-agents.conf (legacy)')
        self.assertEqual(out['agents'], ['agy:gemini', 'direct:claude'])
        repo = self.root / 'repo'
        git_env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        subprocess.run(['git', 'init', '-q', str(repo)], check=True, env=git_env)
        self.put({
            'outsideAgents': ['direct:gpt', 'direct:claude'],
            'harnesses': {'claude': False},
            'outsideAgentScopes': [{'repo': str(repo), 'agents': ['direct:gpt', 'direct:claude'], 'allow': ['delegate']}],
        })
        out = self.status()
        self.assertEqual(out['source'], 'host-local.json')
        self.assertEqual(out['agents'], ['direct:gpt'])
        self.assertEqual(out['families'], ['gpt'])
        self.assertEqual(out['runners'], ['direct'])
        self.assertIsInstance(out['limited'], dict)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.object(commands.agent_runner, 'precheck', return_value='unavailable'):
            self.assertEqual(commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', '--cwd', str(repo), 'task']), 2)
        self.assertIn('direct:claude', err.getvalue())

    def test_transport_harness_permissions(self):
        self.put({'harnesses': {'claude': False, 'codex': False}, 'kiroGateway': {'mode': 'local'}})
        names = ['kiro-gw:claude', 'kiro-gw:gpt', 'kiro-acp:claude', 'kiro-acp:gpt', 'kiro-cli:claude', 'agy:gemini']
        live, skipped = state.filter_allowed(names)
        self.assertEqual(live, ['kiro-cli:claude', 'agy:gemini'])
        self.assertEqual([name for name, _ in skipped], names[:4])

    def test_init_and_precheck_skip_disallowed_before_probing(self):
        self.put({'harnesses': {'claude': False, 'codex': False, 'agy': False, 'kiro-cli': False}, 'kiroGateway': {'mode': 'none'}})
        with patch.object(commands, '_probe', side_effect=AssertionError('disallowed probe')), patch.object(commands.shutil, 'which', return_value=None):
            self.assertEqual(commands.main(['init']), 0)
        self.assertEqual(json.loads(self.path.read_text())['outsideAgents'], [])
        with patch.object(commands.agent_runner, '_gateway_up', side_effect=AssertionError('gateway probe')):
            self.assertIn('disallowed', commands.agent_runner.precheck('kiro-gw:claude', dict(os.environ)))

    def test_init_preserves_and_does_not_overwrite(self):
        self.put({'profiles': ['work'], 'quota': {'a': 1}, 'unknown': 7})
        with patch.object(commands, '_probe', side_effect=lambda n, cwd: (n, 'ok' if n == 'direct:gpt' else 'no')), patch.object(commands.shutil, 'which', return_value=None):
            self.assertEqual(commands.main(['init']), 0)
            d = json.loads(self.path.read_text())
            self.assertEqual(d['outsideAgents'], ['direct:gpt'])
            self.assertIn('checkedAt', d['detected'])
            self.assertIn('claude', d['detected']['harnesses'])
            self.assertEqual((d['profiles'], d['quota'], d['unknown']), (['work'], {'a': 1}, 7))
            self.put({**d, 'outsideAgents': ['agy:gemini']})
            self.assertEqual(commands.main(['init']), 0)
            self.assertEqual(json.loads(self.path.read_text())['outsideAgents'], ['agy:gemini'])
            self.assertEqual(commands.main(['init', '--force']), 0)
            self.assertEqual(json.loads(self.path.read_text())['outsideAgents'], ['direct:gpt'])

    def test_migrate_without_probe_and_corrupt_fallback(self):
        (self.root / 'outside-agents.conf').write_text('agy\nclaude\n')
        self.path.write_text('{')
        self.assertEqual(self.status()['agents'], ['agy:gemini', 'direct:claude'])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(commands.main(['status']), 0)
        self.assertIn('run: outside-agent.sh init --migrate', out.getvalue())
        with patch.object(commands.agent_runner, 'precheck', return_value='unavailable'), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', 'task']), 2)
        with patch.object(commands, '_probe', side_effect=AssertionError('probed')), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(commands.main(['init', '--migrate']), 0)
        self.assertEqual(self.path.read_text(), '{')
        self.put({'profiles': ['work']})
        with patch.object(commands, '_probe', side_effect=AssertionError('probed')):
            self.assertEqual(commands.main(['init', '--migrate']), 0)
        self.assertEqual(json.loads(self.path.read_text())['profiles'], ['work'])
        self.assertEqual(json.loads(self.path.read_text())['outsideAgents'], ['agy:gemini', 'direct:claude'])
        self.assertTrue((self.root / 'outside-agents.conf').exists())


if __name__ == '__main__':
    unittest.main()
