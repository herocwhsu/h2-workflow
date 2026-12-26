import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import quota

NOW = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
POLICY = {"softCap": 0.6, "reserveCap": 0.85, "bucket": 0.1, "recoveryMargin": 0.05}


class QuotaTests(unittest.TestCase):
    def test_agy_weekly(self):
        text = (Path(__file__).parent / 'fixtures' / 'agy-usage.txt').read_text()
        result = quota.parse_agy_usage(text)
        self.assertAlmostEqual(result['antigravity-gemini'][0], .37)
        self.assertEqual(result['antigravity-claude'], (.03, '2026-12-28T08:37:07Z'))

    def test_bands_and_buckets(self):
        for ratio, prev, expected in [(0.599, 0, 0), (.60, 0, 1), (.56, 1, 1), (.549, 1, 0), (.85, 0, 2), (None, 1, 0)]:
            self.assertEqual(quota.band_for(ratio, prev, POLICY), expected)
        self.assertEqual(quota.bucket_for(None, POLICY), 5)
        self.assertEqual(quota.bucket_for(.6, POLICY), 6)
        self.assertEqual(quota.bucket_for(.85, POLICY), 8)
        self.assertEqual(quota.bucket_for(1.5, POLICY), 9)

    def test_calibration(self):
        cal = {'usedRatio': .82, 'at': (NOW - timedelta(days=2)).isoformat()}
        self.assertAlmostEqual(quota.claude_estimate(100, 200, cal, 10, NOW), .87)
        cal['at'] = (NOW - timedelta(days=8)).isoformat()
        self.assertEqual(quota.claude_estimate(100, 200, cal, 10, NOW), .5)

    def test_codex_weekly_and_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); p = root / 'sessions' / 'x.jsonl'; p.parent.mkdir()
            p.write_text(json.dumps({'timestamp':'2026-12-26T10:00:00Z','type':'event_msg','payload':{'type':'token_count','rate_limits':{'secondary':{'used_percent':42,'resets_at':1798500000}}}})+'\n')
            result = quota.codex_weekly(root)
            self.assertEqual(result['usedRatio'], .42)
            self.assertEqual(result['at'], '2026-12-26T10:00:00Z')
            self.assertEqual(datetime.fromisoformat(result['resetsAt']).timestamp(), 1798500000)

    def test_burn_all_sources_filter_and_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); agent = root/'agent'; home = root/'home'
            def rows(path, data):
                path.parent.mkdir(parents=True, exist_ok=True); path.write_text(''.join(json.dumps(x)+'\n' for x in data)); os.utime(path, (NOW.timestamp(), NOW.timestamp()))
            recent = (NOW-timedelta(days=1)).isoformat(); old = (NOW-timedelta(days=9)).isoformat()
            def pi(ts, cost): return {'timestamp':ts,'message':{'role':'assistant','provider':'anthropic','usage':{'cost':{'total':cost}}}}
            rows(agent/'sessions'/'s.jsonl', [pi(recent, 2), pi(old, 100)])
            rows(agent/'sessions'/'old.jsonl', [pi(recent, 100)]); os.utime(agent/'sessions'/'old.jsonl', ((NOW-timedelta(days=9)).timestamp(),)*2)
            rows(agent/'state'/'usage-ledger.jsonl', [{'provider':'anthropic','ts':recent,'costUsd':3}])
            rows(agent/'state'/'usage-ledger.jsonl.1', [{'provider':'anthropic','ts':recent,'costUsd':4}])
            cc = {'type':'assistant','timestamp':recent,'message':{'id':'same','model':'claude-opus-5-5','usage':{'input_tokens':1000000}}}
            rows(home/'.claude'/'projects'/'p'/'s.jsonl', [cc, cc])
            burn, since = quota.claude_burn(agent, home, NOW, NOW-timedelta(days=2))
            self.assertEqual(burn, 13)
            self.assertEqual(since, 13)

    def test_cached_groups_only_reads_valid_cache(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'PI_CODING_AGENT_DIR': tmp}), patch('subprocess.run', side_effect=AssertionError('must not run subprocess')):
            path = Path(tmp) / 'state' / 'quota-snapshot.json'
            self.assertEqual(quota.cached_groups(), {})
            path.parent.mkdir()
            for bad in ('{', '{"groups": []}', 'null'):
                path.write_text(bad)
                self.assertEqual(quota.cached_groups(), {})
            groups = {'kiro': {'band': 1, 'bucket': 7}}
            path.write_text(json.dumps({'groups': groups}))
            self.assertEqual(quota.cached_groups(), groups)

    def test_cli_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); env = dict(os.environ, HOME=tmp, PI_CODING_AGENT_DIR=str(root/'agent'), PATH='/usr/bin:/bin')
            script = str(Path(__file__).with_name('quota.py'))
            first = subprocess.run([sys.executable, script, 'snapshot', '--json'], env=env, text=True, capture_output=True, check=True)
            cache = root/'agent'/'state'/'quota-snapshot.json'
            data = json.loads(first.stdout); self.assertEqual(json.loads(cache.read_text()), data)
            data['computedAt'] = 'cached'; cache.write_text(json.dumps(data))
            second = subprocess.run([sys.executable, script, 'snapshot', '--json'], env=env, text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(second.stdout)['computedAt'], 'cached')


if __name__ == '__main__': unittest.main()
