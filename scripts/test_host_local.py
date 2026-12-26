import contextlib
import io
import json
import os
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

    def test_source_and_filtered_status_json(self):
        (self.root / 'outside-agents.conf').write_text('agy\nclaude\n')
        out = self.status()
        self.assertEqual(out['source'], 'outside-agents.conf (legacy)')
        self.assertEqual(out['agents'], ['agy:gemini', 'direct:claude'])
        self.put({'outsideAgents': ['direct:gpt', 'direct:claude'], 'harnesses': {'claude': False}})
        out = self.status()
        self.assertEqual(out['source'], 'host-local.json')
        self.assertEqual(out['agents'], ['direct:gpt'])
        self.assertEqual(out['families'], ['gpt'])
        self.assertEqual(out['runners'], ['direct'])
        self.assertIsInstance(out['limited'], dict)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.object(commands.agent_runner, 'precheck', return_value='unavailable'):
            self.assertEqual(commands.main(['run', '--purpose', 'delegate', '--from', 'gemini', 'task']), 2)
        self.assertIn('direct:claude', err.getvalue())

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
