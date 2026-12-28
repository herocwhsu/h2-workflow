#!/usr/bin/env python3
"""Tests for scripts/limits.py: usage/rate-limit parsing, quota groups and the shared limits store."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

SCRIPT = pathlib.Path(__file__).resolve().parent / "limits.py"
spec = importlib.util.spec_from_file_location("limits", SCRIPT)
limits = importlib.util.module_from_spec(spec)
sys.modules["limits"] = limits
spec.loader.exec_module(limits)

TPE = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 19, 14, 0, tzinfo=TPE)  # a Saturday


def at(y, mo, d, h, mi=0, s=0, tz=TPE):
    return datetime(y, mo, d, h, mi, s, tzinfo=tz)


class TestParseLimit(unittest.TestCase):
    def check(self, text, kind, n):
        got = limits.parse_limit(text, NOW)
        self.assertIsNotNone(got, text)
        self.assertEqual(got.kind, kind, text)
        if n is None:
            self.assertIsNone(got.n, text)
        else:
            self.assertEqual(got.n, n, f"{text}: {got.n}")

    def test_claude_code_usage_limits(self):
        self.check("Claude usage limit reached. Your limit will reset at 3pm (Asia/Taipei)", "exhausted", at(2026, 12, 19, 15))
        self.check("5-hour limit reached \u2219 resets 1:30pm", "exhausted", at(2026, 12, 20, 13, 30))
        self.check("You've hit your weekly limit \u00b7 resets Mon 12:00am", "exhausted", at(2026, 12, 21, 0))
        epoch = int(at(2026, 12, 19, 16).timestamp())
        self.check(f"Claude AI usage limit reached|{epoch}", "exhausted", at(2026, 12, 19, 16))

    def test_codex_usage_limits(self):
        self.check("You've hit your usage limit. Upgrade to Pro or try again in 2 days 3 hours.", "exhausted", at(2026, 12, 21, 17))
        self.check("You have hit your ChatGPT usage limit (plus plan). Try again in ~142 min.", "exhausted", at(2026, 12, 19, 16, 22))
        self.check("You've hit your usage limit. Or try again at Dec 20th, 2026 2:02 PM.", "exhausted", at(2026, 12, 20, 14, 2))

    def test_gemini_and_agy(self):
        self.check("Individual quota reached. Resets in 143h57m55s.", "exhausted", at(2026, 12, 25, 13, 57, 55))
        self.check(
            '429 RESOURCE_EXHAUSTED quota metric GenerateRequestsPerMinute "retryDelay": "37s"',
            "burst",
            NOW + timedelta(minutes=2),
        )
        self.check(
            "429 RESOURCE_EXHAUSTED quotaId GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            "exhausted",
            datetime(2026, 12, 19, 0, 0, tzinfo=ZoneInfo("America/Los_Angeles")),  # 14:00 Taipei is 22:00 the day before in PT
        )
        self.check("transport error (ResourceExhausted, HTTP 429): Your quota will reset after 4m12s.", "burst", NOW + timedelta(minutes=4, seconds=12))

    def test_anthropic_api_and_pi_retry_delay(self):
        self.check('429 {"type":"error","error":{"type":"rate_limit_error","message":"Rate limit"}}', "burst", NOW + timedelta(minutes=2))
        self.check("Server requested 3600s retry delay (max: 60s). rate limited", "exhausted", NOW + timedelta(hours=1))

    def test_kiro_monthly(self):
        self.check("ServiceQuotaExceededException: MONTHLY_REQUEST_COUNT", "exhausted", datetime(2027, 1, 1, tzinfo=timezone.utc))
        self.check("You've reached your monthly usage limit. Please return next month", "exhausted", datetime(2027, 1, 1, tzinfo=timezone.utc))

    def test_exhausted_without_a_time_leaves_n_to_the_group_default(self):
        self.check("Claude usage limit reached.", "exhausted", None)

    def test_not_limits(self):
        for text in (
            '529 {"type":"error","error":{"type":"overloaded_error"}}',
            'Model "x/y" not found',
            "at run (/src/foo.ts:429:3)",
            "401 Unauthorized",
            "",
        ):
            self.assertIsNone(limits.parse_limit(text, NOW), text)
        self.assertTrue(limits.is_overloaded('529 {"type":"error","error":{"type":"overloaded_error"}}'))

    def test_log_timestamps_do_not_shadow_the_reset_time(self):
        self.check("2026-12-19T06:00:00Z ERROR 429 Individual quota reached. Resets in 143h57m55s.", "exhausted", at(2026, 12, 25, 13, 57, 55))
        self.check('{"timestamp":"2026-12-19T06:00:00Z","error":"usage limit","resets_at":"2026-12-19T11:00:00Z"}', "exhausted", at(2026, 12, 19, 19))
        self.check("req|1700000000 429 Individual quota reached. Resets in 3h.", "exhausted", at(2026, 12, 19, 17))

    def test_units_need_a_word_boundary(self):
        self.check("You hit your usage limit. Try again in 1 month.", "exhausted", None)
        self.check("429 Too Many Requests: requested 10 documents exceeds rate limit", "burst", NOW + timedelta(minutes=2))

    def test_status_forms_and_openai_quota(self):
        for text in ('{"status": 429}', '{"code": "429"}', "HTTP status=429", "Request failed with HTTP 429."):
            self.assertIsNotNone(limits.parse_limit(text, NOW), text)
        self.check("429 You exceeded your current quota, please check your plan and billing details.", "exhausted", None)
        self.assertTrue(limits.is_overloaded('{"status": 529}'))

    def test_time_zone_words_and_weekday_comma(self):
        self.check("usage limit reached, resets at 10:00 AM UTC", "exhausted", datetime(2026, 12, 19, 10, tzinfo=timezone.utc))  # NOW is 06:00 UTC
        self.check("usage limit reached, resets at 3pm (PT)", "exhausted", datetime(2026, 12, 19, 15, tzinfo=ZoneInfo("America/Los_Angeles")))
        self.check("You've hit your weekly limit, resets Mon, 12:00am", "exhausted", at(2026, 12, 21, 0))

    def test_odd_inputs_do_not_crash(self):
        leap = datetime(2028, 2, 29, 16, 0, tzinfo=TPE)
        self.assertIsNotNone(limits.parse_limit("usage limit reached. resets Feb 29 3pm", leap))
        self.assertIsNotNone(limits.parse_limit("429 rate limit retryDelay: 999999999999999s", NOW))

    def test_other_limits_are_not_usage_limits(self):
        for text in (
            "Error: context limit reached (200000 tokens)",
            "Max turns limit reached",
            "Error: output token limit reached",
            "prompt is too long: 429 tokens > limit",
        ):
            self.assertIsNone(limits.parse_limit(text, NOW), text)
        self.assertIsNotNone(limits.parse_limit("Kiro: request limit reached", NOW))

    def test_reset_far_in_the_future_or_past_is_ignored(self):
        self.check("usage limit reached, try again at Jan 1st, 2030 2:00 PM", "exhausted", None)


CATALOG = {
    "quotaGroups": {
        "kiro": {"providers": ["kiro-claude", "kiro-codex"], "outside": ["kiro-cli:claude", "kiro-gw:gpt"], "default": "next-month"},
        "chatgpt-sub": {"providers": ["openai-codex"], "outside": ["direct:gpt"], "default": "5h"},
        "antigravity-gemini": {"providers": ["antigravity/gemini-*"], "outside": ["agy:gemini"], "default": "1h"},
        "antigravity-claude": {"providers": ["antigravity/claude-*"], "default": "1h"},
        "antigravity": {"providers": ["antigravity"], "default": "1h"},
        "claude-sub": {"providers": ["anthropic:oauth"], "outside": ["direct:claude"], "default": "5h"},
        "anthropic-api": {"providers": ["anthropic"], "default": "1h"},
    }
}


class TestQuotaGroups(unittest.TestCase):
    def test_models_and_outside_agents_map_to_shared_groups(self):
        g = lambda src, auth=None: limits.quota_group(src, CATALOG, auth)
        self.assertEqual(g("model:kiro-claude/claude-opus-5.5"), "kiro")
        self.assertEqual(g("agent:kiro-gw:gpt"), "kiro")
        self.assertEqual(g("model:openai-codex/gpt-5.3-codex"), "chatgpt-sub")
        self.assertEqual(g("agent:direct:gpt"), "chatgpt-sub")
        self.assertEqual(g("model:antigravity/claude-opus-5-5"), "antigravity-claude")
        self.assertEqual(g("model:antigravity/gemini-4-neon"), "antigravity-gemini")
        self.assertEqual(g("agent:agy:gemini"), "antigravity-gemini")
        self.assertEqual(g("model:antigravity/gpt-oss-120b"), "antigravity")
        self.assertEqual(g("model:anthropic/claude-opus-5-5", "oauth"), "claude-sub")
        self.assertEqual(g("model:anthropic/claude-opus-5-5", "api_key"), "anthropic-api")
        self.assertEqual(g("model:local/llama"), "local")


class TestStore(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.td.name) / "state" / "limits.json"

    def tearDown(self):
        self.td.cleanup()

    def record(self, key, n, kind="exhausted", rng=lambda: 0.5, now=NOW):
        return limits.record(self.path, key, n, kind, "reason", "subagent", "x", now=now, rng=rng)

    def test_until_is_n_plus_up_to_ten_minutes_of_jitter(self):
        e = self.record("group:kiro", at(2026, 12, 19, 15), rng=lambda: 0.5)
        self.assertEqual(datetime.fromisoformat(e["until"]), at(2026, 12, 19, 15, 5))
        e = self.record("group:a", at(2026, 12, 19, 15), rng=lambda: 0.0)
        self.assertEqual(datetime.fromisoformat(e["until"]), at(2026, 12, 19, 15))
        e = self.record("group:b", at(2026, 12, 19, 15), rng=lambda: 0.999)
        self.assertLess(datetime.fromisoformat(e["until"]), at(2026, 12, 19, 15, 10))

    def test_a_repeat_failure_does_not_rejitter_or_shorten(self):
        first = self.record("group:kiro", at(2026, 12, 19, 15), rng=lambda: 0.1)
        again = self.record("group:kiro", at(2026, 12, 19, 15), rng=lambda: 0.9)
        self.assertEqual(again["until"], first["until"])
        later = self.record("group:kiro", at(2026, 12, 19, 16), rng=lambda: 0.0)
        self.assertEqual(datetime.fromisoformat(later["until"]), at(2026, 12, 19, 16))

    def test_a_slightly_later_n_inside_the_current_block_keeps_it(self):
        first = self.record("group:kiro", at(2026, 12, 19, 19), rng=lambda: 0.9)
        again = self.record("group:kiro", at(2026, 12, 19, 19, 0, 5), rng=lambda: 0.05, now=at(2026, 12, 19, 14, 0, 5))
        self.assertEqual(again["until"], first["until"])

    def test_jitter_is_elapsed_time_across_dst(self):
        la = ZoneInfo("America/Los_Angeles")
        n = datetime(2026, 11, 1, 1, 55, tzinfo=la, fold=0)
        e = self.record("group:dst", n, rng=lambda: 1.0, now=datetime(2026, 11, 1, 1, 0, tzinfo=la))
        self.assertEqual((datetime.fromisoformat(e["until"]) - n).total_seconds(), 600)

    def test_blocking_checks_model_and_group_keys_and_expires(self):
        self.record("group:claude-sub", at(2026, 12, 19, 15), rng=lambda: 0.0)
        keys = ["model:anthropic/claude-opus-5-5", "group:claude-sub"]
        self.assertEqual(limits.blocking(self.path, keys, NOW)["key"], "group:claude-sub")
        self.assertIsNone(limits.blocking(self.path, keys, at(2026, 12, 19, 15, 1)))

    def test_blocking_reports_the_latest_of_model_and_group(self):
        self.record("model:anthropic/claude-opus-5-5", at(2026, 12, 19, 14, 2), kind="burst", rng=lambda: 0.0)
        self.record("group:claude-sub", at(2026, 12, 19, 19), rng=lambda: 0.0)
        hit = limits.blocking(self.path, ["model:anthropic/claude-opus-5-5", "group:claude-sub"], NOW)
        self.assertEqual(hit["key"], "group:claude-sub")

    def test_expired_entries_are_pruned_on_write(self):
        self.record("group:old", at(2026, 12, 19, 14, 30), rng=lambda: 0.0)
        self.record("group:new", at(2026, 12, 19, 18), rng=lambda: 0.0, now=at(2026, 12, 19, 15))
        data = json.loads(self.path.read_text())
        self.assertEqual(sorted(data["limits"]), ["group:new"])

    def test_reason_is_redacted(self):
        limits.record(self.path, "group:x", at(2026, 12, 19, 15), "exhausted",
                      "Incorrect API key provided: sk-proj-abcDEF1234567890xyz", "outside", "x", now=NOW, rng=lambda: 0)
        self.assertNotIn("sk-proj", self.path.read_text())

    def test_clear_removes_keys(self):
        self.record("group:a", at(2026, 12, 19, 15))
        self.record("group:b", at(2026, 12, 19, 15))
        limits.clear(self.path, ["group:a", "model:none"])
        self.assertEqual(sorted(json.loads(self.path.read_text())["limits"]), ["group:b"])

    def test_concurrent_writers_do_not_lose_keys(self):
        script = (
            "import sys, importlib.util, pathlib\n"
            "from datetime import datetime, timedelta, timezone\n"
            f"spec = importlib.util.spec_from_file_location('limits', {str(SCRIPT)!r})\n"
            "m = importlib.util.module_from_spec(spec); sys.modules['limits'] = m; spec.loader.exec_module(m)\n"
            "now = datetime.now(timezone.utc)\n"
            "for i in range(15):\n"
            "    m.record(pathlib.Path(sys.argv[1]), f'group:{sys.argv[2]}-{i}', now + timedelta(hours=1), 'exhausted', 'r', 's', 'b', now=now)\n"
        )
        procs = [subprocess.Popen([sys.executable, "-c", script, str(self.path), tag]) for tag in ("a", "b", "c")]
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0)
        data = json.loads(self.path.read_text())
        self.assertEqual(len(data["limits"]), 45)


class TestCli(unittest.TestCase):
    def run_cli(self, *args, stdin=""):
        env = {**os.environ, "H2_LIMITS_FILE": str(self.path), "H2_LIMITS_CATALOG": str(self.catalog)}
        res = subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, text=True, capture_output=True, env=env, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = pathlib.Path(self.td.name) / "limits.json"
        self.catalog = pathlib.Path(self.td.name) / "catalog.json"
        self.catalog.write_text(json.dumps(CATALOG), encoding="utf-8")

    def tearDown(self):
        self.td.cleanup()

    def test_record_then_check(self):
        out = self.run_cli("record", "--source", "model:antigravity/gemini-4-neon", stdin="Individual quota reached. Resets in 3h.")
        self.assertTrue(out["limited"])
        self.assertEqual(out["key"], "group:antigravity-gemini")
        checked = self.run_cli("check", "model:antigravity/gemini-4-hydrogen", "model:antigravity/claude-opus-5-5", "agent:agy:gemini")
        self.assertIn("model:antigravity/gemini-4-hydrogen", checked)
        self.assertIn("agent:agy:gemini", checked)
        self.assertNotIn("until", checked["model:antigravity/claude-opus-5-5"])
        self.assertEqual(checked["model:antigravity/gemini-4-hydrogen"]["kind"], "exhausted")
        self.assertEqual(checked["model:antigravity/gemini-4-hydrogen"]["key"], "group:antigravity-gemini")
        self.assertIn("until", checked["model:antigravity/gemini-4-hydrogen"])

    def test_exhausted_without_time_uses_the_group_default(self):
        out = self.run_cli("record", "--source", "agent:direct:gpt", stdin="You've hit your usage limit.")
        n = datetime.fromisoformat(out["n"])
        self.assertAlmostEqual((n - datetime.now(timezone.utc)).total_seconds(), 5 * 3600, delta=120)

    def test_a_burst_is_scoped_to_the_model(self):
        out = self.run_cli("record", "--source", "model:anthropic/claude-opus-5-5", "--auth", "oauth",
                           stdin='429 {"type":"error","error":{"type":"rate_limit_error"}}')
        self.assertEqual(out["key"], "model:anthropic/claude-opus-5-5")

    def test_not_a_limit_records_nothing(self):
        out = self.run_cli("record", "--source", "model:x/y", stdin="boom")
        self.assertEqual(out, {"limited": False})
        self.assertFalse(self.path.exists())


class TestQuotaCheck(unittest.TestCase):
    def test_corrupt_quota_preserves_hard_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = pathlib.Path(tmp)
            (agent / 'state').mkdir()
            snapshot = agent / 'state' / 'quota-snapshot.json'
            until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            (agent / 'state' / 'limits.json').write_text(json.dumps({'limits': {'group:kiro': {'until': until, 'kind': 'exhausted'}}}))
            env = {**os.environ, 'PI_CODING_AGENT_DIR': tmp, 'H2_LIMITS_FILE': str(agent / 'state' / 'limits.json')}
            source = 'model:kiro-claude/example'
            for entry in ('corrupt', {'band': '1', 'bucket': 3}, {'band': 1, 'bucket': 10}):
                snapshot.write_text(json.dumps({'groups': {'kiro': entry}}))
                proc = subprocess.run([sys.executable, str(SCRIPT), 'check', source], env=env, text=True, capture_output=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                result = json.loads(proc.stdout)[source]
                self.assertEqual((result['key'], result['band'], result['bucket']), ('group:kiro', 0, 5))

    def test_cli_cached_quota_auth_and_neutral(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = pathlib.Path(tmp)
            (agent / "auth.json").write_text(json.dumps({"anthropic": {"type": "oauth"}}))
            (agent / "state").mkdir()
            (agent / "state" / "quota-snapshot.json").write_text(json.dumps({"groups": {"claude-sub": {"band": 1, "bucket": 8}}}))
            env = {**os.environ, "PI_CODING_AGENT_DIR": tmp, "H2_LIMITS_FILE": str(agent / "limits.json")}
            source = "model:anthropic/claude-opus-5-5"
            def run():
                return json.loads(subprocess.check_output([sys.executable, str(SCRIPT), "check", source], env=env))
            self.assertEqual(run()[source], {"group": "claude-sub", "band": 1, "bucket": 8})
            (agent / "state" / "quota-snapshot.json").unlink()
            self.assertEqual(run()[source], {"group": "claude-sub", "band": 0, "bucket": 5})

    def test_redact_matches_shared_short_vectors(self):
        vec_path = pathlib.Path(__file__).resolve().parent.parent / "extensions" / "lib" / "redaction.cases.json"
        vectors = json.loads(vec_path.read_text(encoding="utf-8"))["short"]
        for c in vectors:
            self.assertEqual(limits.redact("".join(c["parts"])), c["expected"], f"vector {c['name']}")

    def test_cli_check_surfaces_errors_when_catalog_or_quota_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = pathlib.Path(tmp)
            bad_catalog = agent / "bad-catalog.json"
            bad_catalog.write_text("{not valid json", encoding="utf-8")
            env = {
                **os.environ,
                "PI_CODING_AGENT_DIR": tmp,
                "H2_LIMITS_FILE": str(agent / "limits.json"),
                "H2_LIMITS_CATALOG": str(bad_catalog),
            }
            out = json.loads(subprocess.check_output([sys.executable, str(SCRIPT), "check", "model:a/x"], env=env))
            self.assertIn("_errors", out)
            self.assertTrue(any("catalog" in e.lower() for e in out["_errors"]), out)


if __name__ == "__main__":
    unittest.main()
