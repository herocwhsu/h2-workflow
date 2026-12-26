import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from outside_agents import runner


class TestGatewayProbe(unittest.TestCase):
    def test_disabled_gateway_is_never_probed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'HOME': tmp, 'PI_CODING_AGENT_DIR': tmp}):
            pathlib.Path(tmp, 'host-local.json').write_text('{"kiroGateway":{"mode":"none"}}')
            with patch.object(runner, '_gateway_up', side_effect=AssertionError('must not probe')):
                self.assertIn('not local', runner.precheck('kiro-gw:claude', dict(os.environ)))
