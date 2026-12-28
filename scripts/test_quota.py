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
    def test_invalid_previous_and_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); agent = root / 'agent'; state = agent / 'state'; state.mkdir(parents=True)
            for previous in ({'groups': 'bad'}, {'groups': {'antigravity-gemini': 'bad'}}, {'groups': {'antigravity-gemini': {'band': 'bad'}}}):
                for budget in (0, -1, 'bad', None):
                    (state / 'quota-snapshot.json').write_text(json.dumps(previous))
                    (agent / 'host-local.json').write_text(json.dumps({'quota': {'claude-sub': {'weeklyBudgetUsd': budget}}}))
                    result = quota.snapshot(True, agent, root, lambda: '', NOW)
                    self.assertEqual(result['groups']['antigravity-gemini']['band'], 0)
                    self.assertEqual(result['groups']['claude-sub']['usedRatio'], 0)

    def test_codex_null_and_fallback_and_expiry(self):
        from cli_sync.parsers.codex import latest_rate_limits_with_timestamp
        now = datetime.now(timezone.utc)
        def event(limits, ts):
            return {'timestamp': ts, 'type': 'event_msg', 'payload': {'type': 'token_count', 'rate_limits': limits}}
        valid = {'secondary': {'used_percent': 42, 'resets_at': (now + timedelta(days=1)).timestamp()}}
        self.assertEqual(latest_rate_limits_with_timestamp([event(valid, 'first'), event(None, 'last')]), (valid, 'first'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); sessions = root / 'sessions'; sessions.mkdir()
            older = sessions / 'older.jsonl'; newer = sessions / 'newer.jsonl'
            older.write_text(json.dumps(event(valid, 'first')) + '\n')
            newer.write_text(json.dumps(event(None, 'last')) + '\n')
            os.utime(older, (now.timestamp()-10,)*2); os.utime(newer, (now.timestamp(),)*2)
            self.assertEqual(quota.codex_weekly(root)['usedRatio'], .42)
            valid['secondary']['resets_at'] = (now - timedelta(days=1)).timestamp()
            older.write_text(json.dumps(event(valid, 'first')) + '\n')
            self.assertIsNone(quota.codex_weekly(root))

    def test_stale_preserves_hysteresis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); agent = root / 'agent'
            def refresh(ratio):
                text = '' if ratio is None else f'Gemini\tweekly\t{(1-ratio)*100}%'
                return quota.snapshot(True, agent, root, lambda: text, NOW)['groups']['antigravity-gemini']
            first = refresh(.70); stale = refresh(None); later = refresh(.58); recovered = refresh(.549)
            self.assertEqual([first['band'], stale['band'], later['band'], recovered['band']], [1, 1, 1, 0])
            self.assertTrue(stale['stale'])
            self.assertEqual((stale['usedRatio'], stale['source'], stale['at']), (first['usedRatio'], first['source'], first['at']))

    def test_boundaries(self):
        policy = {**POLICY, 'softCap': .75, 'recoveryMargin': .25}
        self.assertEqual(quota.band_for(.5, 1, policy), 1)
        self.assertEqual(quota.band_for(.55, 1, POLICY), 1)
        self.assertEqual(quota.bucket_for(-.1, POLICY), 0)

    def test_claude_partial_rows_and_nulls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); path = root / '.claude' / 'projects' / 'p' / 's.jsonl'; path.parent.mkdir(parents=True)
            def row(output):
                return {'type': 'assistant', 'timestamp': NOW.isoformat(), 'message': {'id': 'x', 'model': 'claude-opus-5-5', 'usage': {'input_tokens': None, 'output_tokens': output}}}
            path.write_text(''.join(json.dumps(row(n)) + '\n' for n in (1, 1000000)))
            os.utime(path, (NOW.timestamp(),)*2)
            from host_sync.catalog import estimate_cost_usd
            self.assertEqual(quota.claude_burn(root / 'agent', root, NOW)[0], estimate_cost_usd('claude-opus-5-5', 0, 1000000, 0, 0))

    def test_import_is_lightweight(self):
        code = "import sys; import quota; assert not any(m == 'cli_sync' or m.startswith('cli_sync.') or m == 'host_sync' or m.startswith('host_sync.') for m in sys.modules)"
        proc = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).parent, text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_agy_windows_and_expiry(self):
        text = 'Gemini\tWeekly Limit Remaining\t70%\t2099-01-01T00:00:00Z\nGemini\tFive Hour Limit Remaining\t8%\t2099-01-01T00:00:00Z'
        windows = quota.parse_agy_usage(text)['antigravity-gemini']
        self.assertEqual(windows['5h']['usedRatio'], .92)
        self.assertEqual(windows['weekly']['usedRatio'], .3)

    def test_expired_previous_window_is_not_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); agent = root / 'agent'; state = agent / 'state'; state.mkdir(parents=True)
            old = {'usedRatio': .92, 'band': 2, 'bucket': 9, 'source': 'server', 'at': (NOW-timedelta(hours=2)).isoformat(), 'window': '5h', 'resetsAt': (NOW-timedelta(hours=1)).isoformat(), 'windows': {'5h': {'usedRatio': .92, 'resetsAt': (NOW-timedelta(hours=1)).isoformat()}}}
            (state/'quota-snapshot.json').write_text(json.dumps({'groups': {'antigravity-gemini': old}}))
            entry = quota.snapshot(True, agent, root, lambda: '', NOW)['groups']['antigravity-gemini']
            self.assertIsNone(entry['usedRatio'])

    def test_cached_claude_falls_back_when_observation_expires(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'PI_CODING_AGENT_DIR': tmp, 'HOME': tmp}):
            root = Path(tmp); state = root / 'state'; state.mkdir()
            now = datetime.now(timezone.utc)
            (state/'quota-observed-claude-sub.json').write_text(json.dumps({'at': now.isoformat(), 'windows': {'5h': {'usedRatio': .92, 'resetsAt': (now + timedelta(seconds=1)).isoformat()}}}))
            quota.snapshot(True, root, root, lambda: '', now)
            with patch('quota.datetime') as clock:
                clock.now.return_value = now + timedelta(seconds=2)
                clock.fromisoformat.side_effect = datetime.fromisoformat
                entry = quota.cached_groups()['claude-sub']
            self.assertEqual((entry['source'], entry['window'], entry['usedRatio']), ('estimate', 'weekly', 0))

    def test_observed_overlays_cached_snapshot(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'PI_CODING_AGENT_DIR': tmp, 'HOME': tmp}):
            state = Path(tmp) / 'state'; state.mkdir()
            now = datetime.now(timezone.utc)
            (state / 'quota-snapshot.json').write_text(json.dumps({'groups': {'claude-sub': {'band': 0, 'source': 'estimate', 'at': now.isoformat()}}}))
            (state / 'quota-observed-claude-sub.json').write_text(json.dumps({'at': now.isoformat(), 'windows': {'5h': {'usedRatio': .92, 'resetsAt': (now + timedelta(hours=1)).isoformat()}}}))
            result = quota.cached_groups()['claude-sub']
            self.assertEqual((result['window'], result['band'], result['usedRatio']), ('5h', 2, .92))

    def test_agy_weekly(self):
        text = (Path(__file__).parent / 'fixtures' / 'agy-usage.txt').read_text()
        result = quota.parse_agy_usage(text)
        self.assertAlmostEqual(result['antigravity-gemini']['weekly']['usedRatio'], .37)
        self.assertEqual(result['antigravity-claude']['weekly'], {'usedRatio': .03, 'resetsAt': '2026-12-28T08:37:07Z'})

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
            reset = int((datetime.now(timezone.utc) + timedelta(days=1)).timestamp())
            p.write_text(json.dumps({'timestamp':'2026-12-26T10:00:00Z','type':'event_msg','payload':{'type':'token_count','rate_limits':{'secondary':{'used_percent':42,'resets_at':reset}}}})+'\n')
            result = quota.codex_weekly(root)
            self.assertEqual(result['usedRatio'], .42)
            self.assertEqual(result['at'], '2026-12-26T10:00:00Z')
            self.assertEqual(datetime.fromisoformat(result['resetsAt']).timestamp(), reset)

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

    def test_hysteresis_resets_when_binding_window_expires(self):
        from unittest.mock import patch
        now = datetime.now(timezone.utc)
        expired = (now - timedelta(hours=1)).isoformat()
        unexpired = (now + timedelta(days=2)).isoformat()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'PI_CODING_AGENT_DIR': tmp, 'HOME': tmp}):
            root = Path(tmp); state = root / 'state'; state.mkdir()
            prev_agy = {
                'usedRatio': .92, 'band': 2, 'bucket': 9, 'source': 'server', 'at': (now - timedelta(hours=2)).isoformat(),
                'window': '5h', 'resetsAt': expired,
                'windows': {'5h': {'usedRatio': .92, 'resetsAt': expired}, 'weekly': {'usedRatio': .56, 'resetsAt': unexpired}},
            }
            prev_claude = {
                'usedRatio': .92, 'band': 2, 'bucket': 9, 'source': 'server', 'at': (now - timedelta(hours=2)).isoformat(),
                'window': '5h', 'resetsAt': expired,
                'windows': {'5h': {'usedRatio': .92, 'resetsAt': expired}},
                'estimate': {'usedRatio': .56, 'source': 'estimate', 'at': (now - timedelta(hours=2)).isoformat(), 'resetsAt': None, 'window': 'weekly'},
            }
            (state / 'quota-snapshot.json').write_text(json.dumps({'groups': {'antigravity-gemini': prev_agy, 'claude-sub': prev_claude}}))
            cached = quota.cached_groups()
            self.assertEqual(cached['antigravity-gemini']['band'], 0)
            self.assertEqual(cached['claude-sub']['band'], 0)

            fresh = f'Gemini\tFive Hour Limit Remaining\t95%\t{unexpired}\nGemini\tWeekly Limit Remaining\t44%\t{unexpired}'
            snap_fresh = quota.snapshot(True, root, root, lambda: fresh, now)['groups']['antigravity-gemini']
            self.assertEqual(snap_fresh['band'], 0)

            (state / 'quota-snapshot.json').write_text(json.dumps({'groups': {'antigravity-gemini': prev_agy}}))
            snap_failed = quota.snapshot(True, root, root, lambda: '', now)['groups']['antigravity-gemini']
            self.assertEqual(snap_failed['band'], 0)

            unexpired_prev = {
                'usedRatio': .92, 'band': 2, 'bucket': 9, 'source': 'server', 'at': (now - timedelta(hours=1)).isoformat(),
                'window': '5h', 'resetsAt': unexpired,
                'windows': {'5h': {'usedRatio': .92, 'resetsAt': unexpired}},
            }
            (state / 'quota-snapshot.json').write_text(json.dumps({'groups': {'antigravity-gemini': unexpired_prev}}))
            snap_kept = quota.snapshot(True, root, root, lambda: fresh, now)['groups']['antigravity-gemini']
            self.assertEqual(snap_kept['band'], 1)
            (state / 'quota-snapshot.json').write_text(json.dumps({'groups': {'antigravity-gemini': unexpired_prev}}))
            snap_failed_kept = quota.snapshot(True, root, root, lambda: '', now)['groups']['antigravity-gemini']
            self.assertEqual(snap_failed_kept['band'], 2)

    def test_older_observed_does_not_beat_newer_server_snapshot(self):
        from unittest.mock import patch
        now = datetime.now(timezone.utc)
        t_1h = (now - timedelta(hours=1)).isoformat()
        t_2h = (now - timedelta(hours=2)).isoformat()
        expired = (now - timedelta(minutes=30)).isoformat()
        unexpired = (now + timedelta(days=2)).isoformat()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'PI_CODING_AGENT_DIR': tmp, 'HOME': tmp}):
            root = Path(tmp); state = root / 'state'; state.mkdir()
            (state / 'quota-snapshot.json').write_text(json.dumps({'groups': {
                'chatgpt-sub': {'usedRatio': .10, 'band': 0, 'bucket': 1, 'source': 'server', 'at': t_1h, 'window': '5h', 'resetsAt': expired, 'windows': {'5h': {'usedRatio': .10, 'resetsAt': expired}}}
            }}))
            (state / 'quota-observed-chatgpt-sub.json').write_text(json.dumps({'at': t_2h, 'windows': {'weekly': {'usedRatio': .90, 'resetsAt': unexpired}}}))
            cached = quota.cached_groups()['chatgpt-sub']
            self.assertIsNone(cached['usedRatio'])

            (state / 'quota-snapshot.json').write_text(json.dumps({'groups': {
                'chatgpt-sub': {'usedRatio': .10, 'band': 0, 'bucket': 1, 'source': 'server', 'at': t_1h, 'window': 'weekly', 'resetsAt': unexpired, 'windows': {'weekly': {'usedRatio': .10, 'resetsAt': unexpired}}}
            }}))
            with patch('quota.codex_weekly', return_value=None):
                snap = quota.snapshot(True, root, root, lambda: '', now)['groups']['chatgpt-sub']
            self.assertEqual(snap['usedRatio'], .10)
            self.assertTrue(snap.get('stale'))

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
            with patch('quota.limits.load_catalog', return_value={}):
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

    def test_concurrent_refresh_serializes_and_reuses_fresh_snapshot(self):
        import concurrent.futures
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []
            lock = threading.Lock()
            fresh_agy = "Gemini Models\tWeekly Limit Remaining\t60%\t2099-01-01T00:00:00Z\n"

            def slow_agy():
                with lock:
                    calls.append(1)
                time.sleep(0.15)
                return fresh_agy

            def run_once():
                return quota.snapshot(
                    refresh=True,
                    agent=root,
                    home=root,
                    agy_runner=slow_agy,
                    now=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
                    min_refresh_interval_s=60,
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                futs = [pool.submit(run_once) for _ in range(3)]
                results = [f.result() for f in futs]

            self.assertEqual(len(calls), 1, f"expected single agy probe under lock, got {len(calls)}")
            for res in results:
                self.assertAlmostEqual(res['groups']['antigravity-gemini']['usedRatio'], 0.4)

    def test_min_interval_shortcut_applies_observed_overlay_and_resumes_after_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
            calls = []

            def agy():
                calls.append(1)
                return "Gemini Models\tWeekly Limit Remaining\t60%\t2099-01-01T00:00:00Z\n"

            first = quota.snapshot(refresh=True, agent=root, home=root, agy_runner=agy, now=t0, min_refresh_interval_s=60)
            self.assertEqual(len(calls), 1)
            self.assertEqual(first['groups']['claude-sub']['source'], 'estimate')

            # Newer observed server header written 5s later must appear even inside min_refresh_interval_s
            obs_path = root / 'state' / 'quota-observed-claude-sub.json'
            obs_path.write_text(json.dumps({
                'at': (t0 + timedelta(seconds=5)).isoformat(),
                'windows': {
                    '5h': {'usedRatio': 0.92, 'resetsAt': (t0 + timedelta(hours=4)).isoformat()},
                },
            }))

            second = quota.snapshot(
                refresh=True,
                agent=root,
                home=root,
                agy_runner=agy,
                now=t0 + timedelta(seconds=10),
                min_refresh_interval_s=60,
            )
            self.assertEqual(len(calls), 1, "shortcut should skip agy re-probe within interval")
            self.assertEqual(second['groups']['claude-sub']['source'], 'server')
            self.assertAlmostEqual(second['groups']['claude-sub']['usedRatio'], 0.92)
            self.assertEqual(second['groups']['claude-sub']['band'], 2)

            # After interval elapses, probe runs again
            quota.snapshot(
                refresh=True,
                agent=root,
                home=root,
                agy_runner=agy,
                now=t0 + timedelta(seconds=61),
                min_refresh_interval_s=60,
            )
            self.assertEqual(len(calls), 2)

            # Backward clock skew (now < computedAt) must not suppress refresh
            quota.snapshot(
                refresh=True,
                agent=root,
                home=root,
                agy_runner=agy,
                now=t0 - timedelta(seconds=10),
                min_refresh_interval_s=60,
            )
            self.assertEqual(len(calls), 3)


if __name__ == '__main__': unittest.main()
