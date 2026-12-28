#!/usr/bin/env python3
"""Unit tests for sync-cli-sessions.py (Claude Code, Codex CLI & agy -> Langfuse)."""

import importlib.util
import json
import os
import pathlib
import sqlite3
import tempfile
import time
import unittest
import unittest.mock

SCRIPT_PATH = pathlib.Path(__file__).with_name("sync-cli-sessions.py")


def load_module():
    spec = importlib.util.spec_from_file_location("sync_cli_sessions", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_jsonl(path: pathlib.Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb(*fields) -> bytes:
    """Encode (field_no, value) pairs: int -> varint, str/bytes -> length-delimited."""
    out = bytearray()
    for num, val in fields:
        if isinstance(val, int):
            out += _varint(num << 3) + _varint(val)
        else:
            raw = val.encode() if isinstance(val, str) else val
            out += _varint((num << 3) | 2) + _varint(len(raw)) + raw
    return bytes(out)


def ts(sec: int, nanos: int = 0) -> bytes:
    return pb((1, sec), (2, nanos)) if nanos else pb((1, sec))


def write_agy_db(path: pathlib.Path, conv_id: str, steps: list[tuple[int, int, int, bytes]],
                 gens: list[bytes], workspace: str, parent: str = "", root: str = "") -> None:
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer, status integer, "
               "error_details blob, step_payload blob)")
    db.execute("CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob)")
    db.execute("CREATE TABLE trajectory_metadata_blob (id text PRIMARY KEY, data blob)")
    for idx, stype, status, payload in steps:
        db.execute("INSERT INTO steps VALUES (?,?,?,?,?)", (idx, stype, status, None, payload))
    for i, g in enumerate(gens):
        db.execute("INSERT INTO gen_metadata VALUES (?,?)", (i, g))
    meta = [(6, root or conv_id), (7, workspace)]
    if parent:
        meta.append((5, parent))
    db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (pb(*meta),))
    db.commit()
    db.close()


class TestSyncCliSessions(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_codex_latest_rate_limits_and_trace_metadata(self):
        from cli_sync.parsers.codex import latest_rate_limits, parse_codex_session
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "session.jsonl"
            limits = {"primary": {"used_percent": 42, "window_minutes": 300, "resets_at": 123},
                      "secondary": {"used_percent": 9, "window_minutes": 10080, "resets_at": 456}}
            rows = [
                {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": 1}}}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "hello"}},
                {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}},
            ]
            write_jsonl(path, rows)
            self.assertEqual(latest_rate_limits(path), limits)
            self.assertEqual(parse_codex_session(path)[0]["body"]["metadata"]["codex_rate_limits"], limits)
            self.assertIsNone(latest_rate_limits([{"type": "event_msg", "payload": {"type": "token_count", "rate_limits": "bad"}}]))
            self.assertIsNone(latest_rate_limits([]))

    def test_otel_sync_does_not_resend_completed_codex_turn_when_quota_changes(self):
        def turn(n, used_percent):
            timestamp = f"2026-12-25T10:00:0{n}Z"
            return [
                {"timestamp": timestamp, "type": "turn_context", "payload": {"turn_id": f"t{n}", "model": "gpt-5"}},
                {"timestamp": timestamp, "type": "response_item", "payload": {"type": "message", "role": "user", "content": f"turn {n}"}},
                {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": used_percent}}}},
                {"timestamp": timestamp, "type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "done"}},
            ]

        def post(events, cfg, *, on_batch_sent, **kwargs):
            on_batch_sent([event["id"] for event in events])
            return len(events), 0

        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "rollout-test.jsonl"
            state = path.with_name("state.json")
            args = unittest.mock.MagicMock(
                agent="codex", file=str(path), since_hours=0, force=False, dry_run=False,
                capture="sanitized", quiet=True, prune_days=0.0, include_tmp=False,
            )
            cfg = {"host": "http://localhost:3000", "api_mode": "otel", "capture": "sanitized"}
            with unittest.mock.patch.object(self.mod, "post_events", side_effect=post) as send:
                write_jsonl(path, turn(1, 10))
                self.assertEqual(self.mod._run_sync(args, cfg, state), 0)
                write_jsonl(path, turn(1, 10) + turn(2, 20))
                os.utime(path, (time.time() + 10, time.time() + 10))
                self.assertEqual(self.mod._run_sync(args, cfg, state), 0)

            self.assertEqual(send.call_count, 2)
            first, second = ([e for e in call.args[0] if e["type"] == "trace-create"] for call in send.call_args_list)
            self.assertEqual(len(first), 1)
            self.assertEqual(len(second), 1)
            self.assertNotEqual(first[0]["id"], second[0]["id"])
            self.assertEqual(first[0]["body"]["metadata"]["codex_rate_limits"], {"primary": {"used_percent": 10}})
            self.assertEqual(second[0]["body"]["metadata"]["codex_rate_limits"], {"primary": {"used_percent": 20}})

    def test_kiro_and_agy_family_mappings(self):
        from cli_sync.parsers.agy import _infer_agy_provider
        from cli_sync.parsers.kiro import parse_kiro_session
        for model, agy, kiro in [("o3", "openai", "gpt"), ("opus", "anthropic", "claude"), ("gemini-example", "google", "other"), ("unknown", "google", "other")]:
            with self.subTest(model=model), tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp) / "messages.jsonl"
                path.with_name("session.json").write_text(json.dumps({"modelId": model}))
                write_jsonl(path, [{"payload": {"type": "user", "content": "hello"}}])
                self.assertEqual(_infer_agy_provider(model), agy)
                self.assertEqual(parse_kiro_session(path)[0]["body"]["metadata"]["agent"], f"kiro-cli:{kiro}")

    def test_claude_session_merges_message_blocks_links_tools_subagents_and_redacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sess_id = "sess-claude-001"
            main_jsonl = root / f"{sess_id}.jsonl"
            sub_jsonl = root / sess_id / "subagents" / "agent-sub123.jsonl"

            write_jsonl(main_jsonl, [
                {
                    "type": "api-request-route",
                    "provider": "customEndpoint",
                    "sessionId": sess_id,
                },
                {
                    "type": "user",
                    "uuid": "u-1",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "cwd": "/Users/dev/Project/sample-simulator",
                    "gitBranch": "feat/PROJ-1001",
                    "timestamp": "2026-12-10T06:00:00.000Z",
                    "message": {
                        "role": "user",
                        "content": "Fix bug with API_KEY=supersecret123456",
                    },
                },
                # Claude emits multiple assistant rows for the same message.id (text + tool_use)
                {
                    "type": "assistant",
                    "uuid": "a-1a",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:02.000Z",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "model": "claude-sonnet-5.5",
                        "content": [{"type": "text", "text": "Checking files"}],
                        "usage": {"input_tokens": 1000, "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a-1b",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:03.000Z",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "model": "claude-sonnet-5.5",
                        "content": [
                            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pytest"}},
                            {"type": "tool_use", "id": "toolu_2", "name": "Read", "input": {"file_path": "a.py"}},
                        ],
                        "usage": {"input_tokens": 1000, "output_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    },
                },
                {
                    "type": "user",
                    "uuid": "u-toolres",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:05.000Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "exit 1 failed", "is_error": True},
                            {"type": "tool_result", "tool_use_id": "toolu_2", "content": "file ok", "is_error": False},
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a-2",
                    "isSidechain": False,
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:10.000Z",
                    "message": {
                        "id": "msg_2",
                        "role": "assistant",
                        "model": "claude-sonnet-5.5",
                        "content": [{"type": "text", "text": "Fixed it."}],
                        "usage": {"input_tokens": 2000, "output_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    },
                },
            ])

            write_jsonl(sub_jsonl, [
                {
                    "type": "user",
                    "uuid": "sub-u1",
                    "isSidechain": True,
                    "agentId": "sub123",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:04.000Z",
                    "message": {"role": "user", "content": "Review this diff"},
                },
                {
                    "type": "assistant",
                    "uuid": "sub-a1",
                    "isSidechain": True,
                    "agentId": "sub123",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-10T06:00:06.000Z",
                    "message": {
                        "id": "msg_sub_1",
                        "role": "assistant",
                        "model": "claude-opus-5.5",
                        "content": [{"type": "text", "text": "LGTM"}],
                        "usage": {"input_tokens": 500, "output_tokens": 10},
                    },
                },
            ])

            events1 = self.mod.parse_claude_session(main_jsonl, capture="sanitized")
            events2 = self.mod.parse_claude_session(main_jsonl, capture="sanitized")

            # Idempotent deterministic IDs
            self.assertEqual([e["id"] for e in events1], [e["id"] for e in events2])

            traces = [e for e in events1 if e["type"] == "trace-create"]
            gens = [e for e in events1 if e["type"] == "generation-create"]
            spans = [e for e in events1 if e["type"] == "span-create"]
            scores = [e for e in events1 if e["type"] == "score-create"]

            self.assertEqual(len(traces), 1)
            trace = traces[0]["body"]
            self.assertEqual(trace["sessionId"], sess_id)
            self.assertIn("agent:claude-kiro", trace["tags"])
            self.assertIn("project:sample-simulator", trace["tags"])
            self.assertIn("work:feat/PROJ-1001", trace["tags"])
            self.assertIn("API_KEY=<REDACTED>", trace["input"])
            self.assertNotIn("supersecret123456", trace["input"])
            # 2 main generations (msg_1 deduplicated + msg_2) + 1 subagent generation
            self.assertEqual(len(gens), 3)
            self.assertEqual(trace["metadata"]["turns"], 2)
            self.assertEqual(trace["metadata"]["input_tokens"], 3000)
            self.assertEqual(trace["metadata"]["output_tokens"], 70)
            self.assertGreater(trace["metadata"]["cost_usd"], 0)

            tool_spans = [s["body"] for s in spans if s["body"]["name"].startswith("tool:")]
            self.assertEqual(len(tool_spans), 2)
            bash_span = next(s for s in tool_spans if s["name"] == "tool:Bash")
            self.assertEqual(bash_span["level"], "ERROR")
            read_span = next(s for s in tool_spans if s["name"] == "tool:Read")
            self.assertEqual(read_span["level"], "DEFAULT")

            sub_spans = [s["body"] for s in spans if s["body"]["name"].startswith("subagent:")]
            self.assertEqual(len(sub_spans), 1)
            self.assertEqual(sub_spans[0]["traceId"], trace["id"])

            # 1 of 2 tool calls succeeded -> tool_success_rate = 0.5
            score_map = {s["body"]["name"]: s["body"]["value"] for s in scores}
            self.assertAlmostEqual(score_map["tool_success_rate"], 0.5)
            self.assertEqual(score_map["turns_per_trace"], 2)
            self.assertEqual(score_map["tool_calls_per_trace"], 2)
            # kiro-claude with zero cache read/write skips emitting misleading 0.0 cache_hit_rate
            self.assertNotIn("cache_hit_rate", score_map)
            self.assertEqual(trace["endTime"], "2026-12-10T06:00:10.000Z")
            self.assertTrue(bash_span.get("statusMessage"))

    def test_codex_session_parses_turns_usage_tools_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = pathlib.Path(tmp) / "rollout-2026-12-10T07-09-00-sess-codex-001.jsonl"
            write_jsonl(jsonl, [
                {
                    "timestamp": "2026-12-10T07:09:10.000Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "sess-codex-001",
                        "cwd": "/Users/dev/Project/sample-simulator",
                        "model_provider": "kiro",
                        "cli_version": "0.174.0",
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:10.100Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "task_started",
                        "turn_attribution": {"turn_id": "turn-1"},
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:10.200Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "thread_settings_applied",
                        "thread_settings": {"model": "claude-sonnet-5.5"},
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:10.300Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Run tests and check status"}],
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:11.000Z",
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call",
                        "call_id": "call_1",
                        "name": "exec_command",
                        "input": "pytest",
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:12.000Z",
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call_output",
                        "call_id": "call_1",
                        "output": "Command exited with code 0\n5 passed",
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:14.000Z",
                    "type": "token_usage_record",
                    "payload": {
                        "turn_id": "turn-1",
                        "response_id": "resp_1",
                        "model": "claude-sonnet-5.5",
                        "usage": {
                            "input_tokens": 5915,
                            "cached_input_tokens": 0,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 40,
                            "total_tokens": 5955,
                        },
                    },
                },
                {
                    "timestamp": "2026-12-10T07:09:14.500Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "turn_id": "turn-1",
                        "last_agent_message": "All 5 tests passed.",
                        "duration_ms": 4400,
                        "time_to_first_token_ms": 1200,
                    },
                },
            ])

            events = self.mod.parse_codex_session(jsonl, capture="sanitized")
            traces = [e for e in events if e["type"] == "trace-create"]
            gens = [e for e in events if e["type"] == "generation-create"]
            spans = [e for e in events if e["type"] == "span-create"]
            scores = [e for e in events if e["type"] == "score-create"]

            self.assertEqual(len(traces), 1)
            trace = traces[0]["body"]
            self.assertEqual(trace["sessionId"], "sess-codex-001")
            self.assertIn("agent:codex-kiro", trace["tags"])
            self.assertIn("project:sample-simulator", trace["tags"])
            self.assertEqual(trace["input"], "Run tests and check status")
            self.assertEqual(trace["output"], "All 5 tests passed.")
            self.assertEqual(trace["metadata"]["input_tokens"], 5915)
            self.assertEqual(trace["metadata"]["output_tokens"], 40)
            self.assertGreater(trace["metadata"]["cost_usd"], 0)
            self.assertEqual(trace["metadata"]["duration_ms"], 4400)

            self.assertEqual(len(gens), 1)
            self.assertEqual(gens[0]["body"]["model"], "kiro/claude-sonnet-5.5")
            self.assertEqual(gens[0]["body"]["usage"]["input"], 5915)

            self.assertEqual(len(spans), 1)
            self.assertEqual(spans[0]["body"]["name"], "tool:exec_command")
            self.assertEqual(spans[0]["body"]["level"], "DEFAULT")

            score_map = {s["body"]["name"]: s["body"]["value"] for s in scores}
            self.assertAlmostEqual(score_map["tool_success_rate"], 1.0)
            self.assertEqual(score_map["turns_per_trace"], 1)
            self.assertEqual(score_map["tool_calls_per_trace"], 1)
            self.assertNotIn("cache_hit_rate", score_map)

    def test_agy_session_parses_turns_usage_model_tools_and_errors(self):
        base = 1796870560
        user1 = pb((1, 14), (5, pb((1, ts(base)))), (19, pb(
            (2, "<session_instructions>\nrules\n</session_instructions>\n\nRun the tests"),
        )))
        model1 = pb((1, 15), (5, pb(
            (1, ts(base + 1)), (8, ts(base + 5)),
            (9, pb((1, 1537), (2, 5000), (3, 30), (5, 12000), (7, "resp-1"), (9, 20), (10, 10))),
        )), (20, pb((1, "Running tests."))))
        tool_ok = pb((1, 132), (5, pb(
            (1, ts(base + 5)), (8, ts(base + 6)),
            (4, pb((1, "call_1"), (2, "run_command"), (3, '{"CommandLine":"pytest"}'))),
        )), (140, pb((2, pb((1, "5 passed"))))))
        tool_err = pb((1, 132), (5, pb(
            (1, ts(base + 6)), (8, ts(base + 7)),
            (4, pb((1, "call_2"), (2, "read_file"), (3, '{"path":"/nope"}'))),
        )), (31, pb((2, "file not found"))))
        model2 = pb((1, 15), (5, pb(
            (1, ts(base + 7)), (8, ts(base + 9)),
            (9, pb((1, 1537), (2, 300), (3, 15), (5, 17000), (7, "resp-2"))),
        )), (20, pb((1, "5 tests passed; /nope is missing."))))
        user2 = pb((1, 14), (5, pb((1, ts(base + 60)))), (19, pb((2, "thanks"))))
        model3 = pb((1, 15), (5, pb(
            (1, ts(base + 61)), (8, ts(base + 62)),
            (9, pb((1, 1537), (2, 100), (3, 5), (7, "resp-3"))),
        )), (20, pb((1, "You're welcome."))))
        broken = b"\xff\xff\xff"
        gen = pb((1, pb((4, pb((7, "resp-1"))), (19, "gemini-pro-orchestrator-neon"))))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "conv-agy-001.db"
            write_agy_db(db_path, "conv-agy-001", [
                (0, 14, 3, user1), (1, 15, 3, model1), (2, 132, 3, tool_ok),
                (3, 132, 7, tool_err), (4, 15, 3, model2), (5, 101, 3, broken),
                (6, 14, 3, user2), (7, 15, 3, model3),
            ], [gen], "file:///Users/dev/Project/sample-simulator")

            events = self.mod.parse_agy_session(db_path, capture="sanitized")

        traces = [e["body"] for e in events if e["type"] == "trace-create"]
        gens = [e["body"] for e in events if e["type"] == "generation-create"]
        spans = [e["body"] for e in events if e["type"] == "span-create"]
        scores = [e["body"] for e in events if e["type"] == "score-create"]

        self.assertEqual(len(traces), 2)
        t1 = traces[0]
        self.assertEqual(t1["sessionId"], "conv-agy-001")
        self.assertIn("agent:agy", t1["tags"])
        self.assertIn("project:sample-simulator", t1["tags"])
        self.assertEqual(t1["input"], "Run the tests")
        self.assertEqual(t1["output"], "5 tests passed; /nope is missing.")
        self.assertEqual(t1["timestamp"], "2026-12-10T02:42:40.000000Z")
        self.assertEqual(t1["metadata"]["input_tokens"], 5300)
        self.assertEqual(t1["metadata"]["output_tokens"], 45)
        self.assertEqual(t1["metadata"]["cache_read"], 29000)
        self.assertEqual(t1["metadata"]["tool_calls"], 2)
        self.assertEqual(t1["metadata"]["tool_errors"], 1)
        self.assertEqual(t1["metadata"]["model"], "google/gemini-pro-orchestrator-neon")
        # gen 0: (5000*2 + 30*10 + 12000*0.1) / 1e6 = 0.0115; gen 1: unknown -> 0
        self.assertAlmostEqual(t1["metadata"]["cost_usd"], 0.0115)
        self.assertEqual(traces[1]["input"], "thanks")

        self.assertEqual(len(gens), 3)
        self.assertEqual(gens[0]["model"], "google/gemini-pro-orchestrator-neon")
        self.assertEqual(gens[0]["usage"]["input"], 5000)
        self.assertEqual(gens[0]["usage"]["output"], 30)
        self.assertAlmostEqual(gens[0]["usage"]["totalCost"], 0.0115)
        self.assertNotIn("totalCost", gens[1]["usage"])
        self.assertEqual(gens[0]["usageDetails"]["cache_read_input_tokens"], 12000)
        self.assertEqual(gens[0]["traceId"], t1["id"])
        self.assertEqual(gens[2]["traceId"], traces[1]["id"])

        by_name = {s["name"]: s for s in spans}
        self.assertEqual(by_name["tool:run_command"]["level"], "DEFAULT")
        self.assertEqual(by_name["tool:run_command"]["output"], "5 passed")
        self.assertEqual(by_name["tool:read_file"]["level"], "ERROR")
        self.assertEqual(by_name["tool:read_file"]["output"], "file not found")

        tool_scores = [s for s in scores if s["name"] == "tool_success_rate"]
        self.assertEqual(len(tool_scores), 1)
        self.assertAlmostEqual(tool_scores[0]["value"], 0.5)
        score_names = {s["name"] for s in scores}
        self.assertTrue({"turns_per_trace", "tool_calls_per_trace", "cache_hit_rate"}.issubset(score_names))

    def test_agy_subagent_uses_task_message_and_pi_provider_sessions_are_skipped(self):
        base = 1796870560
        task = pb((1, 101), (5, pb((1, ts(base)))), (114, pb(
            (1, "[Message] timestamp=x sender=parent-1 content=Review the diff for bugs"),
            (2, pb((10, pb((1, "Review the diff for bugs"))))),
        )))
        reply = pb((1, 15), (5, pb(
            (1, ts(base + 1)), (8, ts(base + 2)),
            (9, pb((2, 10), (3, 2), (7, "r"))),
        )), (20, pb((1, "No bugs."))))
        bridged = pb((1, 14), (5, pb((1, ts(base)))), (19, pb(
            (2, "hi"),
            (12, pb((12, "file:///Users/dev/.pi/agent/antigravity/bridges/abc"))),
        )))
        with tempfile.TemporaryDirectory() as tmp:
            child = pathlib.Path(tmp) / "child-1.db"
            write_agy_db(child, "child-1", [(0, 101, 3, task), (1, 15, 3, reply)], [],
                         "file:///Users/dev/Project/agent-native", parent="parent-1", root="parent-1")
            parent_db = pathlib.Path(tmp) / "parent-1.db"
            parent_user = pb((1, 14), (5, pb((1, ts(base)))), (19, pb((2, "delegate a review"))))
            write_agy_db(parent_db, "parent-1", [(0, 14, 3, parent_user), (1, 15, 3, reply)], [],
                         "file:///Users/dev/Project/agent-native")
            pi_db = pathlib.Path(tmp) / "pi.db"
            write_agy_db(pi_db, "pi-1", [(0, 14, 3, bridged), (1, 15, 3, reply)], [],
                         "file:///Users/dev/Project")

            child_events = self.mod.parse_agy_session(child)
            parent_events = self.mod.parse_agy_session(parent_db)
            pi_events = self.mod.parse_agy_session(pi_db)

        traces = [e["body"] for e in child_events if e["type"] == "trace-create"]
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["input"], "Review the diff for bugs")
        self.assertEqual(traces[0]["sessionId"], "parent-1")
        self.assertEqual(traces[0]["metadata"]["conversation_id"], "child-1")
        self.assertEqual(traces[0]["metadata"]["parent_session_id"], "parent-1")
        self.assertIn("agy:subagent", traces[0]["tags"])
        child_ids = {e["body"]["id"] for e in child_events}
        parent_ids = {e["body"]["id"] for e in parent_events}
        self.assertTrue(parent_ids)
        self.assertFalse(child_ids & parent_ids)
        self.assertEqual(pi_events, [])

    def test_agy_db_signature_tracks_wal_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "c.db"
            p.write_bytes(b"db")
            wal = pathlib.Path(tmp) / "c.db-wal"
            wal.write_bytes(b"")
            state = {}
            self.mod.mark_synced(p, state)
            os.utime(wal, (1, 1))
            self.assertFalse(self.mod.needs_sync(p, state), "empty WAL touch is not a change")
            wal.write_bytes(b"x" * 64)
            self.assertTrue(self.mod.needs_sync(p, state))
            self.mod.mark_synced(p, state)
            os.utime(wal, (2_000_000_000, 2_000_000_000))
            self.assertTrue(self.mod.needs_sync(p, state), "same-size WAL rewrite after checkpoint")
            wal.unlink()
            self.assertTrue(self.mod.needs_sync(p, state))

    def test_agy_malformed_steps_are_skipped(self):
        good_user = pb((1, 14), (5, pb((1, ts(1796870560)))), (19, pb((2, "hello"))))
        good_model = pb((1, 15), (5, pb((1, ts(1796870561)), (9, pb((2, 7), (3, 1))))), (20, pb((1, "hi"))))
        huge_len = b"\x0a" + b"\xff" * 10 + b"\x01"
        bad_ts = pb((1, 15), (5, pb((1, pb((1, 2**64 - 1))), (9, pb((2, 1))))))
        bytes_usage = pb((1, 15), (5, pb((1, ts(1796870562)), (9, pb((2, b"\x01\x02"), (3, 4))))))
        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "weird#1.db"
            write_agy_db(db_path, "weird", [
                (0, 14, 3, good_user), (1, 15, 3, huge_len), (2, 15, 3, bad_ts),
                (3, 15, 3, bytes_usage), (4, 15, 3, good_model),
            ], [], "file:///Users/dev/Project/x")
            events = self.mod.parse_agy_session(db_path)
        gens = [e["body"] for e in events if e["type"] == "generation-create"]
        self.assertEqual(len([e for e in events if e["type"] == "trace-create"]), 1)
        self.assertEqual([g["usage"]["input"] for g in gens], [1, 0, 7])
        self.assertEqual(gens[1]["usage"]["output"], 4)

    def test_agy_unreadable_db_raises_instead_of_looking_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "locked.db"
            p.write_bytes(b"not a sqlite database at all, just junk bytes" * 4)
            with self.assertRaises(self.mod.AgySessionUnreadable):
                self.mod.parse_agy_session(p)

    def test_agy_reads_closed_wal_db_in_read_only_dir(self):
        user = pb((1, 14), (5, pb((1, ts(1796870560)))), (19, pb((2, "hello"))))
        model = pb((1, 15), (5, pb((1, ts(1796870561)), (9, pb((2, 3))))), (20, pb((1, "hi"))))
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp) / "ro"
            d.mkdir()
            p = d / "closed.db"
            write_agy_db(p, "closed", [(0, 14, 3, user), (1, 15, 3, model)], [], "file:///x/proj")
            db = sqlite3.connect(p)
            db.execute("PRAGMA journal_mode=WAL")
            db.close()
            self.assertFalse((d / "closed.db-wal").exists())
            os.chmod(d, 0o555)
            try:
                events = self.mod.parse_agy_session(p)
            finally:
                os.chmod(d, 0o755)
        self.assertEqual(len([e for e in events if e["type"] == "trace-create"]), 1)

    def test_redacts_google_api_keys(self):
        out = self.mod.format_payload("key " + "AIza" + "SyA1234567890abcdefghijklmnopqrstuv end", "sanitized")
        self.assertNotIn("AIzaSy", out)

    def test_redacts_json_secret_fields_plain_and_escaped(self):
        api_key_val = "abc123" + "def456"
        plain = self.mod.format_payload({"password": "hunter2hunter2", "api_key": api_key_val, "user": "bob"}, "sanitized")
        self.assertNotIn("hunter2", plain)
        self.assertNotIn(api_key_val, plain)
        self.assertIn("bob", plain)
        escaped = self.mod.format_payload(json.dumps({"cmd": json.dumps({"access_token": "tok_secretvalue99"})}), "sanitized")
        self.assertNotIn("tok_secretvalue99", escaped)

    def test_redacts_secret_that_crosses_the_clip_boundary(self):
        secret = "ghp_" + "A" * 36
        text = "x" * (self.mod.MAX_CHARS - 11) + " " + secret + " tail"
        out = self.mod.format_payload(text, "sanitized")
        self.assertNotIn("ghp_", out)
        self.assertNotIn("A" * 6, out)

    def test_save_state_merges_concurrent_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp = pathlib.Path(tmp) / "state.json"
            self.mod.save_state(sp, {"a": [1]})
            self.mod.save_state(sp, {"b": [2]})
            self.assertEqual(json.loads(sp.read_text()), {"a": [1], "b": [2]})
            self.assertEqual([p.name for p in pathlib.Path(tmp).iterdir() if p.suffix == ".tmp"], [])

    def test_estimate_cost_usd_supports_gemini_and_effort_suffixes(self):
        est = self.mod.estimate_cost_usd
        # gemini-4-hydrogen: 1.5 / 7.5 / 0.075
        self.assertAlmostEqual(est("gemini-4-hydrogen", 1_000_000, 100_000, 200_000), 2.265)
        # gemini-4-neon (and -h effort suffix / provider prefix): 2 / 10 / 0.1
        self.assertAlmostEqual(est("gemini-4-neon-h", 100_000, 10_000, 50_000), 0.305)
        self.assertAlmostEqual(est("google/gemini-4-carbon", 100_000, 10_000, 50_000), 0.305)
        self.assertAlmostEqual(est("gemini-pro-orchestrator", 100_000, 10_000, 0), 0.3)
        # gemini-3.x flash & 3.1-pro
        self.assertAlmostEqual(est("gemini-3.7-flash", 1_000_000, 100_000, 0), 1.125)
        self.assertAlmostEqual(est("gemini-3.5-flash", 1_000_000, 100_000, 0), 2.4)
        self.assertAlmostEqual(est("gemini-3.1-pro", 1_000_000, 100_000, 0), 3.2)
        # claude with effort suffix inside agy
        self.assertAlmostEqual(est("claude-sonnet-5-5-medium", 100_000, 10_000, 0), 0.3)
        # unknown stays 0
        self.assertEqual(est("unknown", 10_000, 100, 0), 0.0)

    def test_state_skips_unchanged_files_and_chunks_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "a.jsonl"
            p.write_text("{}\n", encoding="utf-8")
            state = {}
            self.assertTrue(self.mod.needs_sync(p, state))
            self.mod.mark_synced(p, state)
            self.assertFalse(self.mod.needs_sync(p, state))
            p.write_text("{}\n{}\n", encoding="utf-8")
            self.assertTrue(self.mod.needs_sync(p, state))

            chunks = list(self.mod.chunked(list(range(125)), 50))
            self.assertEqual([len(c) for c in chunks], [50, 50, 25])

    def test_claude_session_skips_synthetic_assistant_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sess_id = "sess-claude-synth"
            main_jsonl = root / f"{sess_id}.jsonl"

            write_jsonl(main_jsonl, [
                # Turn 1: only a <synthetic> assistant row -> should produce no trace/generation
                {
                    "type": "user",
                    "uuid": "u-synth-only",
                    "sessionId": sess_id,
                    "cwd": "/tmp/demo",
                    "timestamp": "2026-12-15T00:00:00Z",
                    "message": {"role": "user", "content": "interrupt me"},
                },
                {
                    "type": "assistant",
                    "uuid": "a-synth-1",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-15T00:00:01Z",
                    "message": {
                        "id": "msg_synth_1",
                        "model": "<synthetic>",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "No response requested."}],
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    },
                },
                # Turn 2: real assistant row + trailing <synthetic> stub -> only real generation emitted
                {
                    "type": "user",
                    "uuid": "u-mixed",
                    "sessionId": sess_id,
                    "cwd": "/tmp/demo",
                    "timestamp": "2026-12-15T00:01:00Z",
                    "message": {"role": "user", "content": "hello"},
                },
                {
                    "type": "assistant",
                    "uuid": "a-real-1",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-15T00:01:02Z",
                    "message": {
                        "id": "msg_real_1",
                        "model": "claude-sonnet-5.5",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "hi there"}],
                        "usage": {"input_tokens": 100, "output_tokens": 20},
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a-synth-2",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-15T00:01:03Z",
                    "message": {
                        "id": "msg_synth_2",
                        "model": "<synthetic>",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Interrupted."}],
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    },
                },
            ])

            events = self.mod.parse_claude_session(main_jsonl, capture="sanitized")
            traces = [e for e in events if e["type"] == "trace-create"]
            gens = [e for e in events if e["type"] == "generation-create"]
            self.assertEqual(len(traces), 1)
            self.assertEqual(len(gens), 1)
            self.assertEqual(gens[0]["body"]["model"], "anthropic/claude-sonnet-5.5")
            self.assertEqual(traces[0]["body"]["metadata"]["turns"], 1)

    def test_claude_session_emits_cache_hit_turns_and_tool_call_scores(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sess_id = "sess-claude-scores"
            main_jsonl = root / f"{sess_id}.jsonl"

            write_jsonl(main_jsonl, [
                {
                    "type": "user",
                    "uuid": "u-1",
                    "sessionId": sess_id,
                    "cwd": "/tmp/demo",
                    "timestamp": "2026-12-15T00:00:00Z",
                    "message": {"role": "user", "content": "run check"},
                },
                {
                    "type": "assistant",
                    "uuid": "a-1",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-15T00:00:01Z",
                    "message": {
                        "id": "msg_1",
                        "model": "claude-sonnet-5.5",
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "tc_1", "name": "Bash", "input": {"command": "echo hi"}},
                        ],
                        "usage": {
                            "input_tokens": 100,
                            "output_tokens": 20,
                            "cache_read_input_tokens": 300,
                            "cache_creation_input_tokens": 100,
                        },
                    },
                },
                {
                    "type": "user",
                    "uuid": "u-tr-1",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-15T00:00:02Z",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "tc_1", "content": "hi", "is_error": False}],
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a-2",
                    "sessionId": sess_id,
                    "timestamp": "2026-12-15T00:00:03Z",
                    "message": {
                        "id": "msg_2",
                        "model": "claude-sonnet-5.5",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "done"}],
                        "usage": {
                            "input_tokens": 100,
                            "output_tokens": 10,
                            "cache_read_input_tokens": 400,
                            "cache_creation_input_tokens": 0,
                        },
                    },
                },
            ])

            events = self.mod.parse_claude_session(main_jsonl, capture="sanitized")
            scores = {e["body"]["name"]: e["body"]["value"] for e in events if e["type"] == "score-create"}
            self.assertEqual(scores["turns_per_trace"], 2)
            self.assertEqual(scores["tool_calls_per_trace"], 1)
            self.assertEqual(scores["tool_success_rate"], 1.0)
            # prompt tokens = (100+100) + (300+400) + (100+0) = 1000; cache_read = 700 -> 0.7
            self.assertAlmostEqual(scores["cache_hit_rate"], 0.7)

    def test_codex_cache_hit_rate_does_not_double_count_cached_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = pathlib.Path(tmp) / "rollout-2026-12-15T00-00-00-sess-codex-cache.jsonl"
            write_jsonl(jsonl, [
                {
                    "timestamp": "2026-12-15T00:00:00.000Z",
                    "type": "session_meta",
                    "payload": {"id": "sess-codex-cache", "cwd": "/tmp/demo", "model_provider": "kiro"},
                },
                {
                    "timestamp": "2026-12-15T00:00:01.000Z",
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "t1"},
                },
                {
                    "timestamp": "2026-12-15T00:00:01.100Z",
                    "type": "event_msg",
                    "payload": {"type": "user_message", "message": "check cache"},
                },
                {
                    "timestamp": "2026-12-15T00:00:02.000Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    },
                },
                {
                    "timestamp": "2026-12-15T00:00:02.100Z",
                    "type": "token_usage_record",
                    "payload": {
                        "turn_id": "t1",
                        "response_id": "resp_cache",
                        "model": "gpt-6-luna",
                        "usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 800,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 50,
                            "total_tokens": 1050,
                        },
                    },
                },
            ])
            events = self.mod.parse_codex_session(jsonl, capture="sanitized")
            scores = {e["body"]["name"]: e["body"]["value"] for e in events if e["type"] == "score-create"}
            self.assertAlmostEqual(scores["cache_hit_rate"], 0.8)

    def test_cf_access_headers_and_per_host_state_path(self):
        cfg_local = {
            "host": "http://localhost:3000",
            "public_key": "pk-lf-1",
            "secret_key": "sk-lf-1",
            "cf_client_id": "",
            "cf_client_secret": "",
        }
        h_local = self.mod.build_http_headers(cfg_local)
        self.assertNotIn("CF-Access-Client-Id", h_local)
        self.assertEqual(
            self.mod.state_path_for_host(pathlib.Path("/tmp/agent"), "http://localhost:3000"),
            pathlib.Path("/tmp/agent/cli-sync-state.json"),
        )

        cfg_remote = {
            "host": "https://langfuse.example.com",
            "public_key": "pk-lf-2",
            "secret_key": "sk-lf-2",
            "cf_client_id": "cf-id-123",
            "cf_client_secret": "cf-sec-456",
        }
        h_remote = self.mod.build_http_headers(cfg_remote)
        self.assertEqual(h_remote["CF-Access-Client-Id"], "cf-id-123")
        self.assertEqual(h_remote["CF-Access-Client-Secret"], "cf-sec-456")
        self.assertEqual(
            self.mod.state_path_for_host(pathlib.Path("/tmp/agent"), "https://langfuse.example.com/"),
            pathlib.Path("/tmp/agent/cli-sync-state.langfuse.example.com.json"),
        )

    def test_events_to_otlp_payload_maps_trace_generation_and_ids(self):
        tid = "12345678-1234-5678-1234-567812345678"
        events = [
            {
                "id": "ev-1",
                "type": "trace-create",
                "timestamp": "2026-12-15T12:00:00Z",
                "body": {"id": tid, "timestamp": "2026-12-15T12:00:00Z", "name": "claude-kiro:demo", "tags": ["cli-sync"]},
            },
            {
                "id": "ev-2",
                "type": "generation-create",
                "timestamp": "2026-12-15T12:00:05Z",
                "body": {
                    "id": "abcdef01-2345-6789-abcd-ef0123456789",
                    "traceId": tid,
                    "name": "turn-1",
                    "model": "kiro-claude/claude-sonnet-5.5",
                    "startTime": "2026-12-15T12:00:01Z",
                    "endTime": "2026-12-15T12:00:05Z",
                    "usage": {"input": 100, "output": 20, "totalCost": 0.0004},
                    "usageDetails": {"input": 100, "output": 20, "cache_read_input_tokens": 0},
                },
            },
        ]
        otlp = self.mod.events_to_otlp_payload(events)
        spans = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len(spans), 2)
        self.assertEqual(spans[0]["traceId"], "12345678123456781234567812345678")
        self.assertEqual(len(spans[0]["spanId"]), 16)
        self.assertEqual(spans[1]["parentSpanId"], spans[0]["spanId"])
        gen_attrs = {a["key"]: a["value"] for a in spans[1]["attributes"]}
        self.assertEqual(gen_attrs["langfuse.observation.type"]["stringValue"], "generation")
        self.assertEqual(gen_attrs["langfuse.observation.model.name"]["stringValue"], "kiro-claude/claude-sonnet-5.5")

    def test_otlp_ids_and_timestamps_have_fallbacks(self):
        self.assertRegex(self.mod._to_hex_id("zz", 16), r"^[0-9a-f]{16}$")
        self.assertTrue(self.mod._iso_to_unix_nano(None).isdigit())

    def test_malformed_json_shapes_are_skipped_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = pathlib.Path(tmp) / "sess_bad"
            sdir.mkdir()
            (sdir / "session.json").write_text("[1, 2]", encoding="utf-8")
            msg_file = sdir / "messages.jsonl"
            msg_file.write_text(
                "[1]\n\"text\"\nnot json\n"
                + json.dumps({"timestamp": "2026-12-16T02:00:01Z", "payload": {"type": "user", "content": "hi"}})
                + "\n",
                encoding="utf-8",
            )
            events = self.mod.parse_kiro_session(msg_file, capture="sanitized")
            self.assertTrue(any(e["type"] == "trace-create" for e in events))

            state_path = pathlib.Path(tmp) / "state.json"
            state_path.write_text("[]", encoding="utf-8")
            self.mod.save_state(state_path, {"k": [1]})
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["k"], [1])

    def test_parse_kiro_session_emits_harness_tag_and_credits(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = pathlib.Path(tmp) / "sess_test123"
            sdir.mkdir()
            (sdir / "session.json").write_text(
                json.dumps(
                    {
                        "id": "sess_test123",
                        "workspacePaths": ["/Users/dev/my-repo"],
                        "modelId": "claude-opus-5.5",
                        "createdAt": "2026-12-16T02:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            msg_file = sdir / "messages.jsonl"
            msg_file.write_text(
                "\n".join(
                    [
                        json.dumps({"timestamp": "2026-12-16T02:00:01Z", "payload": {"type": "user", "content": "Review diff"}}),
                        json.dumps({"timestamp": "2026-12-16T02:00:04Z", "payload": {"type": "assistant", "content": "LGTM"}}),
                        json.dumps(
                            {
                                "timestamp": "2026-12-16T02:00:05Z",
                                "payload": {
                                    "type": "usage_summary",
                                    "elapsedTime": 4000,
                                    "status": "success",
                                    "promptTurnSummaries": [{"unit": "credit", "usage": 0.15}],
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            events = self.mod.parse_kiro_session(msg_file, capture="sanitized")
            traces = [e for e in events if e["type"] == "trace-create"]
            gens = [e for e in events if e["type"] == "generation-create"]
            self.assertEqual(len(traces), 1)
            self.assertEqual(len(gens), 1)
            tags = traces[0]["body"]["tags"]
            self.assertIn("harness:kiro-cli", tags)
            self.assertIn("agent:kiro-cli:claude", tags)
            self.assertIn("project:my-repo", tags)
            self.assertEqual(traces[0]["body"]["metadata"]["credits"], 0.15)
            self.assertEqual(gens[0]["body"]["model"], "kiro-cli/claude-opus-5.5")

    def test_exponential_backoff_schedule_and_active_check(self):
        self.assertEqual(self.mod.backoff_delay_secs(1), 3600)
        self.assertEqual(self.mod.backoff_delay_secs(2), 7200)
        self.assertEqual(self.mod.backoff_delay_secs(3), 14400)
        self.assertEqual(self.mod.backoff_delay_secs(5), 57600)
        self.assertEqual(self.mod.backoff_delay_secs(6), 86400)
        self.assertEqual(self.mod.backoff_delay_secs(10), 86400)

        now = 1_700_000_000.0
        state = {}
        self.assertEqual(self.mod.is_backoff_active(state, now=now), (False, 0.0))
        state["_backoff"] = self.mod.next_backoff_entry(state, now=now)
        self.assertEqual(state["_backoff"]["consecutive_failures"], 1)
        active, rem = self.mod.is_backoff_active(state, now=now + 600)
        self.assertTrue(active)
        self.assertAlmostEqual(rem, 3000.0)
        self.assertEqual(self.mod.is_backoff_active(state, now=now + 3601)[0], False)

        # Second failure doubles the delay
        state["_backoff"] = self.mod.next_backoff_entry(state, now=now + 3601)
        self.assertEqual(state["_backoff"]["consecutive_failures"], 2)
        self.assertEqual(state["_backoff"]["delay_secs"], 7200)

    def test_prune_synced_sessions_all_agents_and_safety_invariants(self):
        now = 1_700_000_000.0
        old_ts = now - 35 * 86400
        fresh_ts = now - 5 * 86400

        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            roots = {
                "kiro": base / "kiro",
                "claude": base / "claude",
                "codex": base / "codex",
                "agy": base / "agy",
            }
            # Intentionally omit creating codex dir in first check to verify missing agent dirs are skipped
            (roots["kiro"] / "h1" / "sess_old_synced").mkdir(parents=True)
            k_old = roots["kiro"] / "h1" / "sess_old_synced" / "messages.jsonl"
            k_old.write_text("{}\n")
            os.utime(k_old, (old_ts, old_ts))

            (roots["kiro"] / "h1" / "sess_old_unsynced").mkdir(parents=True)
            k_unsynced = roots["kiro"] / "h1" / "sess_old_unsynced" / "messages.jsonl"
            k_unsynced.write_text("{}\n")
            os.utime(k_unsynced, (old_ts, old_ts))

            (roots["kiro"] / "h1" / "sess_fresh_synced").mkdir(parents=True)
            k_fresh = roots["kiro"] / "h1" / "sess_fresh_synced" / "messages.jsonl"
            k_fresh.write_text("{}\n")
            os.utime(k_fresh, (fresh_ts, fresh_ts))

            (roots["claude"] / "proj").mkdir(parents=True)
            c_old = roots["claude"] / "proj" / "s1.jsonl"
            c_old.write_text("{}\n")
            c_sub = roots["claude"] / "proj" / "s1" / "subagents"
            c_sub.mkdir(parents=True)
            c_sub_f = c_sub / "agent-1.jsonl"
            c_sub_f.write_text("{}\n")
            os.utime(c_old, (old_ts, old_ts))
            os.utime(c_sub_f, (old_ts, old_ts))

            roots["agy"].mkdir(parents=True)
            a_old = roots["agy"] / "conv1.db"
            a_wal = roots["agy"] / "conv1.db-wal"
            a_old.write_bytes(b"db")
            a_wal.write_bytes(b"wal")
            os.utime(a_old, (old_ts, old_ts))
            os.utime(a_wal, (old_ts, old_ts))

            state = {}
            for p in (k_old, k_fresh, c_old, a_old):
                self.mod.mark_synced(p, state)

            # dry_run deletes nothing
            dry = self.mod.prune_synced_sessions("all", state, 30, roots=roots, now=now, dry_run=True)
            self.assertEqual(len(dry), 3)
            self.assertTrue(k_old.exists() and c_old.exists() and a_old.exists())

            # non-finite prune_days must never delete anything
            self.assertEqual(self.mod.prune_synced_sessions("all", state, float("nan"), roots=roots, now=now), [])
            self.assertEqual(self.mod.prune_synced_sessions("all", state, float("inf"), roots=roots, now=now), [])
            self.assertTrue(k_old.exists())

            # real run deletes only old + synced sessions
            pruned = self.mod.prune_synced_sessions("all", state, 30, roots=roots, now=now, dry_run=False)
            self.assertEqual(len(pruned), 3)
            self.assertFalse((roots["kiro"] / "h1" / "sess_old_synced").exists())
            self.assertTrue(k_unsynced.exists())
            self.assertTrue(k_fresh.exists())
            self.assertFalse(c_old.exists())
            self.assertFalse((roots["claude"] / "proj" / "s1").exists())
            self.assertFalse(a_old.exists())
            self.assertFalse(a_wal.exists())

            # save_state prunes missing file keys, respects clear_backoff_matching against fresher concurrent backoff
            future_retry = time.time() + 3600
            state_path = base / "state.json"
            state_path.write_text(json.dumps({
                str(k_old): [1, 2],
                str(k_fresh): state[str(k_fresh)],
                "_backoff": {"consecutive_failures": 1, "next_retry_at": future_retry},
            }))
            # A different/older timestamp does NOT clear a fresher concurrent backoff
            self.mod.save_state(state_path, {}, prune_missing=True, clear_backoff_matching=future_retry - 100)
            saved = json.loads(state_path.read_text())
            self.assertNotIn(str(k_old), saved)
            self.assertIn("_backoff", saved)
            self.assertIn(str(k_fresh), saved)

            # Matching timestamp clears even an active backoff (e.g. --force succeeded)
            self.mod.save_state(state_path, {}, clear_backoff_matching=future_retry)
            saved2 = json.loads(state_path.read_text())
            self.assertNotIn("_backoff", saved2)

            # clock-jump guard: remaining > 24h is treated as expired
            self.assertEqual(
                self.mod.is_backoff_active({"_backoff": {"next_retry_at": now + 200_000}}, now=now),
                (False, 0.0),
            )

    def test_post_json_batch_rejects_207_errors_otlp_rejections_and_html(self):
        class FakeResp:
            def __init__(self, status, body):
                self.status = status
                self._body = body.encode("utf-8")
            def read(self):
                return self._body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        # HTTP 207 with 1 item error -> sent=2, failed=1
        with unittest.mock.patch.object(
            self.mod._NO_REDIRECT_OPENER, "open",
            return_value=FakeResp(207, json.dumps({"successes": [1, 2], "errors": [{"id": "e3"}]})),
        ):
            self.assertEqual(self.mod._post_json_batch("https://x", {}, {}, 3, "ingestion"), (2, 1))

        # OTLP partialSuccess.rejectedSpans -> sent=1, failed=2
        with unittest.mock.patch.object(
            self.mod._NO_REDIRECT_OPENER, "open",
            return_value=FakeResp(200, json.dumps({"partialSuccess": {"rejectedSpans": 2}})),
        ):
            self.assertEqual(self.mod._post_json_batch("https://x", {}, {}, 3, "otlp"), (1, 2))

        # HTML login page masquerading as 200 -> sent=0, failed=3
        with unittest.mock.patch.object(
            self.mod._NO_REDIRECT_OPENER, "open",
            return_value=FakeResp(200, "<html>Sign in</html>"),
        ):
            self.assertEqual(self.mod._post_json_batch("https://x", {}, {}, 3, "ingestion"), (0, 3))

        # Bad LANGFUSE_PRUNE_DAYS env values fall back safely to "30"
        for bad in ("30d", "nan", "-5", "inf"):
            with unittest.mock.patch.dict(os.environ, {"LANGFUSE_PRUNE_DAYS": bad}):
                self.assertEqual(self.mod._parse_prune_days_env("30"), "30")
        with unittest.mock.patch.dict(os.environ, {"LANGFUSE_PRUNE_DAYS": "14"}):
            self.assertEqual(self.mod._parse_prune_days_env("30"), "14")

    def test_otlp_merges_span_create_and_update_computes_root_duration_and_propagates_identity(self):
        tid = "11111111-1111-1111-1111-111111111111"
        sid = "22222222-2222-2222-2222-222222222222"
        events = [
            {
                "id": "ev-trace",
                "type": "trace-create",
                "timestamp": "2026-12-15T12:00:00Z",
                "body": {
                    "id": tid,
                    "timestamp": "2026-12-15T12:00:00Z",
                    "name": "claude:proj",
                    "sessionId": "sess-99",
                    "tags": ["cli-sync", "agent:claude"],
                    "input": "secret prompt",
                    "output": "final answer",
                    "metadata": {"cwd": "/work/proj"},
                },
            },
            {
                "id": "ev-sp-create",
                "type": "span-create",
                "timestamp": "2026-12-15T12:00:01Z",
                "body": {
                    "id": sid,
                    "traceId": tid,
                    "name": "tool:Bash",
                    "startTime": "2026-12-15T12:00:01Z",
                    "input": "ls",
                    "metadata": {"toolName": "Bash"},
                },
            },
            {
                "id": "ev-sp-update",
                "type": "span-update",
                "timestamp": "2026-12-15T12:00:12Z",
                "body": {
                    "id": sid,
                    "traceId": tid,
                    "endTime": "2026-12-15T12:00:12Z",
                    "level": "ERROR",
                    "statusMessage": "exit 1 boom",
                    "output": "boom",
                    "metadata": {"exitCode": 1},
                },
            },
        ]
        otlp = self.mod.events_to_otlp_payload(events)
        spans = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len(spans), 2)
        root, child = spans[0], spans[1]
        self.assertEqual(root["startTimeUnixNano"], self.mod._iso_to_unix_nano("2026-12-15T12:00:00Z"))
        self.assertEqual(root["endTimeUnixNano"], self.mod._iso_to_unix_nano("2026-12-15T12:00:12Z"))
        self.assertEqual(child["parentSpanId"], root["spanId"])
        self.assertEqual(child["name"], "tool:Bash")
        self.assertEqual(child["startTimeUnixNano"], self.mod._iso_to_unix_nano("2026-12-15T12:00:01Z"))
        self.assertEqual(child["endTimeUnixNano"], self.mod._iso_to_unix_nano("2026-12-15T12:00:12Z"))
        self.assertEqual(child["status"], {"code": 2, "message": "exit 1 boom"})
        cattrs = {a["key"]: a["value"] for a in child["attributes"]}
        self.assertEqual(cattrs["langfuse.trace.name"]["stringValue"], "claude:proj")
        self.assertEqual(cattrs["langfuse.session.id"]["stringValue"], "sess-99")
        self.assertEqual(
            [v["stringValue"] for v in cattrs["langfuse.trace.tags"]["arrayValue"]["values"]],
            ["cli-sync", "agent:claude"],
        )
        self.assertNotIn("langfuse.trace.input", cattrs)
        self.assertNotIn("langfuse.trace.output", cattrs)
        self.assertNotIn("langfuse.trace.metadata.cwd", cattrs)
        self.assertEqual(cattrs["langfuse.observation.status_message"]["stringValue"], "exit 1 boom")
        self.assertEqual(cattrs["langfuse.observation.metadata.toolName"]["stringValue"], "Bash")
        self.assertEqual(cattrs["langfuse.observation.metadata.exitCode"]["intValue"], "1")

    def test_post_events_otlp_builds_before_chunking_and_uses_override(self):
        tid = "aaaa1111-1111-1111-1111-111111111111"
        root_ev = {
            "id": "ev-root",
            "type": "trace-create",
            "timestamp": "2026-12-15T12:00:00Z",
            "body": {"id": tid, "timestamp": "2026-12-15T12:00:00Z", "name": "codex:demo", "sessionId": "s1", "tags": ["t1"]},
        }
        children = [
            {
                "id": f"ev-c-{i}",
                "type": "span-create",
                "timestamp": f"2026-12-15T12:00:{i % 60:02d}Z",
                "body": {"id": f"00000000-0000-0000-0000-{i:012x}", "traceId": tid, "name": f"sp-{i}", "startTime": "2026-12-15T12:00:01Z", "endTime": "2026-12-15T12:00:02Z"},
            }
            for i in range(1, 65)
        ]
        sent_payloads = []
        batches_ok = []

        class FakeResp:
            status = 200
            def read(self): return b"{}"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        class FakeOpener:
            def open(self, req, timeout=10):
                sent_payloads.append(json.loads(req.data.decode("utf-8")))
                return FakeResp()

        cfg = {"host": "http://localhost:3000", "public_key": "pk-lf-1", "secret_key": "sk-lf-1", "api_mode": "otel"}
        sent, failed = self.mod.post_events([root_ev, *children], cfg, opener=FakeOpener(), on_batch_sent=batches_ok.append)
        self.assertEqual((sent, failed), (65, 0))
        self.assertEqual(len(sent_payloads), 2)
        batch2_spans = sent_payloads[1]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        root_sid = self.mod._to_hex_id(tid, 16)
        for sp in batch2_spans:
            self.assertEqual(sp["parentSpanId"], root_sid)
            attrs = {a["key"]: a["value"] for a in sp["attributes"]}
            self.assertEqual(attrs["langfuse.trace.name"]["stringValue"], "codex:demo")
            self.assertEqual(attrs["langfuse.session.id"]["stringValue"], "s1")
        self.assertEqual(len(batches_ok), 2)
        self.assertEqual(sum(len(b) for b in batches_ok), 65)

        # Incremental child-only batch with trace_meta_override still gets parentSpanId + identity
        child_only = self.mod.events_to_otlp_payload(
            [children[0]],
            trace_meta_override={tid: {"name": "codex:demo", "sessionId": "s1", "tags": ["t1"]}},
        )
        sp0 = child_only["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(sp0["parentSpanId"], root_sid)
        attrs0 = {a["key"]: a["value"] for a in sp0["attributes"]}
        self.assertEqual(attrs0["langfuse.trace.name"]["stringValue"], "codex:demo")
        self.assertEqual(attrs0["langfuse.session.id"]["stringValue"], "s1")
        self.assertEqual(attrs0["langfuse.trace.tags"]["arrayValue"]["values"], [{"stringValue": "t1"}])

    def test_state_v4_dedup_legacy_list_compat_and_partial_batch_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sess_id = "sess-v4-dedup"
            jsonl = root / f"{sess_id}.jsonl"
            state_path = root / "state.json"
            write_jsonl(jsonl, [
                {
                    "type": "user", "uuid": "u-1", "sessionId": sess_id, "cwd": "/work/myproj",
                    "timestamp": "2026-12-15T10:00:00Z",
                    "message": {"role": "user", "content": "hi"},
                },
                {
                    "type": "assistant", "uuid": "a-1", "sessionId": sess_id,
                    "timestamp": "2026-12-15T10:00:01Z",
                    "message": {"id": "m-1", "model": "claude-sonnet-5.5", "role": "assistant", "content": [{"type": "text", "text": "hello"}], "usage": {"input_tokens": 10, "output_tokens": 5}},
                },
            ])

            # Legacy list state entry stays compatible with needs_sync
            legacy_state = {}
            legacy_state[str(jsonl)] = self.mod._file_signature(jsonl)
            self.assertFalse(self.mod.needs_sync(jsonl, legacy_state))

            # First sync in otel mode sends everything
            posted = []

            def fake_post(events, cfg, opener=None, trace_meta_override=None, on_batch_sent=None):
                posted.append((list(events), trace_meta_override))
                if on_batch_sent:
                    on_batch_sent([e["id"] for e in events])
                return len(events), 0

            cfg = {"host": "http://localhost:3000", "public_key": "pk-lf-1", "secret_key": "sk-lf-1", "api_mode": "otel", "capture": "sanitized"}
            args = unittest.mock.MagicMock(
                agent="claude", file=str(jsonl), since_hours=0, force=False, dry_run=False,
                capture="sanitized", quiet=True, prune_days=0.0, include_tmp=False,
            )
            with unittest.mock.patch.object(self.mod, "post_events", side_effect=fake_post):
                rc = self.mod._run_sync(args, cfg, state_path)
            self.assertEqual(rc, 0)
            saved = json.loads(state_path.read_text())
            self.assertIsInstance(saved[str(jsonl)], dict)
            self.assertIn("sig", saved[str(jsonl)])
            self.assertIn("sent", saved[str(jsonl)])
            self.assertEqual(len(posted), 1)
            first_count = len(posted[0][0])

            # Grow session with turn 2 (same turn 1 already in sent) -> only new events sent, with trace_meta_override
            rows = [json.loads(line) for line in jsonl.read_text().splitlines() if line.strip()]
            rows.append({
                "type": "user", "uuid": "u-2", "sessionId": sess_id, "cwd": "/work/myproj",
                "timestamp": "2026-12-15T10:01:00Z",
                "message": {"role": "user", "content": "second"},
            })
            rows.append({
                "type": "assistant", "uuid": "a-2", "sessionId": sess_id,
                "timestamp": "2026-12-15T10:01:01Z",
                "message": {"id": "m-2", "model": "claude-sonnet-5.5", "role": "assistant", "content": [{"type": "text", "text": "done"}], "usage": {"input_tokens": 12, "output_tokens": 6}},
            })
            write_jsonl(jsonl, rows)
            os.utime(jsonl, (time.time() + 10, time.time() + 10))
            with unittest.mock.patch.object(self.mod, "post_events", side_effect=fake_post):
                rc2 = self.mod._run_sync(args, cfg, state_path)
            self.assertEqual(rc2, 0)
            self.assertEqual(len(posted), 2)
            # Turn 1 trace-create must NOT be re-emitted
            turn1_trace_id = posted[0][0][0]["id"]
            self.assertNotIn(turn1_trace_id, [e["id"] for e in posted[1][0]])
            self.assertEqual(len(posted[1][0]), first_count)
            self.assertIsNotNone(posted[1][1])

            # Partial batch failure persists batch 1 IDs while keeping sig stale
            jsonl2 = root / "sess-partial.jsonl"
            write_jsonl(jsonl2, [
                {
                    "type": "user", "uuid": "p-1", "sessionId": "sess-partial", "cwd": "/work/myproj",
                    "timestamp": "2026-12-15T11:00:00Z",
                    "message": {"role": "user", "content": "p1"},
                },
                {
                    "type": "assistant", "uuid": "pa-1", "sessionId": "sess-partial",
                    "timestamp": "2026-12-15T11:00:01Z",
                    "message": {"id": "pm-1", "model": "claude-sonnet-5.5", "role": "assistant", "content": [{"type": "text", "text": "r1"}], "usage": {"input_tokens": 10, "output_tokens": 5}},
                },
            ])
            args2 = unittest.mock.MagicMock(
                agent="claude", file=str(jsonl2), since_hours=0, force=False, dry_run=False,
                capture="sanitized", quiet=True, prune_days=0.0, include_tmp=False,
            )

            def fake_partial(events, cfg, opener=None, trace_meta_override=None, on_batch_sent=None):
                if on_batch_sent:
                    on_batch_sent([events[0]["id"]])
                return 1, len(events) - 1

            with unittest.mock.patch.object(self.mod, "post_events", side_effect=fake_partial):
                rc3 = self.mod._run_sync(args2, cfg, state_path)
            self.assertEqual(rc3, 1)
            saved_after = json.loads(state_path.read_text())
            entry2 = saved_after[str(jsonl2)]
            self.assertEqual(len(entry2["sent"]), 1)
            self.assertNotEqual(entry2["sig"], self.mod._file_signature(jsonl2))
            self.assertTrue(self.mod.needs_sync(jsonl2, saved_after))

    def test_hardened_redaction_26_patterns_and_adversarial_latency(self):
        self.assertGreaterEqual(len(self.mod.SECRET_PATTERNS) + len(self.mod.NAME_VALUE_PATTERNS) + 1, 27)
        samples = [
            ("pem", "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEowIBAAK\n-----END " + "RSA PRIVATE KEY-----", "MIIEowIBAAK"),
            ("jwt", "tok " + "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U end", "dozjgNryP4"),
            ("lf", "pk-" + "lf-12345678 " + "sk-" + "lf-87654321", "87654321"),
            ("sk_real", "key " + "sk-ant-" + "api03-abcdefghijklmnopqrstuv", "abcdefghijklmnopqrstuv"),
            ("stripe", "sk_" + "live_" + "1234567890abcdef1234", "1234567890abcdef"),
            ("ghpat", "github_" + "pat_" + "a1B2_" * 5, "a1B2_a1B2_"),
            ("ghp", "ghp" + "_" + "Z" * 24, "Z" * 10),
            ("glpat", "glpat" + "-" + "x" * 24, "x" * 10),
            ("npm", "npm" + "_" + "n" * 32, "n" * 10),
            ("slack", "xoxb" + "-" + "1234567890-abcdef", "1234567890"),
            ("xapp", "xapp" + "-" + "1234567890-abcdef", "1234567890"),
            ("aws", "AKIA" + "IOSFODNN7EXAMPLE", "IOSFODNN7EXAMPLE"),
            ("url_auth", "https://alice:" + "hunter2pass" + "@example.com/api", "hunter2pass"),
            ("query", "https://example.com/api?token=" + "secretval99" + "&x=1", "secretval99"),
            ("cookie", "Set-Cookie: session=" + "supercookievalue123", "supercookievalue123"),
            ("bearer", "Bearer " + "eyabcdef1234567890", "eyabcdef1234567890"),
            ("netrc", "machine example.com login bob password " + "netrcsecret99", "netrcsecret99"),
            ("curl_u", "curl -u admin:" + "curlsecret99" + " https://x", "curlsecret99"),
            ("xml", "<api_key>" + "xmlsecret123" + "</api_key>", "xmlsecret123"),
            ("yaml_kv", "name: API_TOKEN\nvalue: " + "k8ssecret99", "k8ssecret99"),
            ("yaml_line", "password: " + "yamlpassword99", "yamlpassword99"),
        ]
        for label, raw, leaked in samples:
            out = self.mod.redact_text(raw)
            self.assertNotIn(leaked, out, f"{label} leaked: {out}")

        # Kebab-case identifier starting with sk- must NOT be redacted
        kebab = "use sk-my-long-kebab-case-identifier here"
        self.assertEqual(self.mod.redact_text(kebab), kebab)

        # Structured dict redacts values under secret keys before json.dumps
        structured = self.mod.format_payload({"credentials": {"nested": "topsecret"}, "ok": "keepme"}, "sanitized")
        self.assertNotIn("topsecret", structured)
        self.assertIn("keepme", structured)

        # Adversarial inputs stay fast (linear time, well under 1s total)
        adversarials = [
            "a" * 50000,
            "sk-" + "a-" * 20000,
            "a." * 20000 + "token",
            "password=" + " " * 20000,
            "Authorization: Bearer " + "a" * 50000,
            "machine " + "x" * 20000 + "\n",
            "machine " + "x " * 10000 + "\n",
            "foo=bar&" * 5000 + "token=",
        ]
        t0 = time.monotonic()
        for adv in adversarials:
            self.mod.redact_text(adv)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 3.0, f"redaction took {elapsed:.2f}s on adversarial inputs")

    def test_is_excluded_cwd_and_tmp_boundary(self):
        self.assertTrue(self.mod.is_excluded_cwd("/tmp"))
        self.assertTrue(self.mod.is_excluded_cwd("/tmp/demo"))
        self.assertTrue(self.mod.is_excluded_cwd("/private/tmp/probe"))
        self.assertTrue(self.mod.is_excluded_cwd("/var/tmp/x"))
        self.assertTrue(self.mod.is_excluded_cwd("/private/var/folders/ab/cd"))
        self.assertFalse(self.mod.is_excluded_cwd("/tmpfoo/bar"))
        self.assertFalse(self.mod.is_excluded_cwd("/Users/dev/my-project"))
        self.assertFalse(self.mod.is_excluded_cwd("/tmp/demo", include_tmp=True))
        with unittest.mock.patch.dict(os.environ, {"LANGFUSE_INCLUDE_TMP": "1"}):
            self.assertFalse(self.mod.is_excluded_cwd("/tmp/demo"))
        with unittest.mock.patch.dict(os.environ, {"LANGFUSE_EXCLUDE_PROJECTS": "secret-proj"}):
            self.assertTrue(self.mod.is_excluded_cwd("/Users/dev/secret-proj"))
        with unittest.mock.patch.dict(os.environ, {"LANGFUSE_EXCLUDE_CWDS": "/Users/dev/scratch"}):
            self.assertTrue(self.mod.is_excluded_cwd("/Users/dev/scratch/sub"))
            self.assertFalse(self.mod.is_excluded_cwd("/Users/dev/scratchpad"))

    def test_sync_excludes_tmp_traces_and_marks_fully_excluded_file_synced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            jsonl = root / "sess-tmp.jsonl"
            state_path = root / "state.json"
            write_jsonl(jsonl, [
                {
                    "type": "user", "uuid": "u-1", "sessionId": "sess-tmp", "cwd": "/tmp/probe-run",
                    "timestamp": "2026-12-15T10:00:00Z",
                    "message": {"role": "user", "content": "probe"},
                },
                {
                    "type": "assistant", "uuid": "a-1", "sessionId": "sess-tmp",
                    "timestamp": "2026-12-15T10:00:01Z",
                    "message": {"id": "m-1", "model": "claude-sonnet-5.5", "role": "assistant", "content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 5, "output_tokens": 2}},
                },
            ])
            cfg = {"host": "http://localhost:3000", "public_key": "pk-lf-1", "secret_key": "sk-lf-1", "api_mode": "otel", "capture": "sanitized"}
            args = unittest.mock.MagicMock(
                agent="claude", file=str(jsonl), since_hours=0, force=False, dry_run=False,
                capture="sanitized", quiet=True, prune_days=0.0, include_tmp=False,
            )
            with unittest.mock.patch.object(self.mod, "post_events") as mock_post:
                rc = self.mod._run_sync(args, cfg, state_path)
            self.assertEqual(rc, 0)
            mock_post.assert_not_called()
            saved = json.loads(state_path.read_text())
            self.assertFalse(self.mod.needs_sync(jsonl, saved))

    def test_agy_associates_tool_calls_populates_gen_input_infers_provider_and_endtime(self):
        base = 1796870560
        user1 = pb((1, 14), (5, pb((1, ts(base)))), (19, pb((2, "check files"))))
        model1 = pb((1, 15), (5, pb(
            (1, ts(base + 1)), (8, ts(base + 2)),
            (9, pb((2, 100), (3, 10), (7, "r1"))),
        )), (20, pb((1, ""))))  # tool-only turn
        tool1 = pb((1, 132), (5, pb(
            (1, ts(base + 2)), (8, ts(base + 3)),
            (4, pb((1, "c1"), (2, "read_file"), (3, '{"path":"a.py"}'))),
        )), (31, pb((2, "permission denied"))))
        model2 = pb((1, 15), (5, pb(
            (1, ts(base + 3)), (8, ts(base + 4)),
            (9, pb((2, 50), (3, 5), (7, "r2"))),
        )), (20, pb((1, "done"))))
        gen1 = pb((1, pb((4, pb((7, "r1"))), (19, "claude-opus-4-6-thinking"))))
        gen2 = pb((1, pb((4, pb((7, "r2"))), (19, "gpt-5-codex"))))
        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "conv-p.db"
            write_agy_db(db_path, "conv-p", [
                (0, 14, 3, user1), (1, 15, 3, model1), (2, 132, 7, tool1), (3, 15, 3, model2),
            ], [gen1, gen2], "file:///work/proj")
            events = self.mod.parse_agy_session(db_path)

        trace = next(e["body"] for e in events if e["type"] == "trace-create")
        gens = [e["body"] for e in events if e["type"] == "generation-create"]
        span = next(e["body"] for e in events if e["type"] == "span-create")
        self.assertEqual(trace["endTime"], "2026-12-10T02:42:44.000000Z")
        self.assertEqual(gens[0]["model"], "anthropic/claude-opus-4-6-thinking")
        self.assertEqual(gens[0]["input"], "check files")
        self.assertEqual(gens[0]["output"], "[tool_calls: read_file]")
        self.assertEqual(gens[1]["model"], "openai/gpt-5-codex")
        self.assertIn("read_file", gens[1]["input"])
        self.assertIn("permission denied", gens[1]["input"])
        self.assertEqual(span["statusMessage"], "permission denied")
        self.assertEqual(trace["metadata"]["provider"], "openai")
        self.assertIn("provider:openai", trace["tags"])

    def test_codex_uncached_cost_endtime_and_status_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = pathlib.Path(tmp) / "rollout-2026-12-15T00-00-00-sess-codex-cost.jsonl"
            write_jsonl(jsonl, [
                {
                    "timestamp": "2026-12-15T00:00:00.000Z", "type": "session_meta",
                    "payload": {"id": "sess-codex-cost", "cwd": "/work/proj", "model_provider": "openai"},
                },
                {
                    "timestamp": "2026-12-15T00:00:01.000Z", "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "t1"},
                },
                {
                    "timestamp": "2026-12-15T00:00:01.500Z", "type": "response_item",
                    "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "exec_command", "input": "false"},
                },
                {
                    "timestamp": "2026-12-15T00:00:02.000Z", "type": "response_item",
                    "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": "Command exited with code 1\nboom"},
                },
                {
                    "timestamp": "2026-12-15T00:00:03.000Z", "type": "token_usage_record",
                    "payload": {
                        "turn_id": "t1", "response_id": "r1", "model": "gpt-5",
                        "usage": {"input_tokens": 1000000, "cached_input_tokens": 800000, "output_tokens": 0, "total_tokens": 1000000},
                    },
                },
                {
                    "timestamp": "2026-12-15T00:00:04.000Z", "type": "event_msg",
                    "payload": {"type": "task_complete", "turn_id": "t1", "last_agent_message": "failed"},
                },
            ])
            events = self.mod.parse_codex_session(jsonl)
        trace = next(e["body"] for e in events if e["type"] == "trace-create")
        gen = next(e["body"] for e in events if e["type"] == "generation-create")
        span = next(e["body"] for e in events if e["type"] == "span-create")
        # gpt-5: uncached 200k * $2/1M = $0.40, cached 800k * $0.20/1M = $0.16 => $0.56 (not $2.16!)
        self.assertEqual(gen["usageDetails"]["input"], 200000)
        self.assertAlmostEqual(gen["usage"]["totalCost"], 0.56)
        self.assertAlmostEqual(trace["metadata"]["cost_usd"], 0.56)
        self.assertEqual(trace["endTime"], "2026-12-15T00:00:04.000Z")
        self.assertEqual(span["level"], "ERROR")
        self.assertIn("boom", span["statusMessage"])

    def test_kiro_elapsed_ms_endtime_and_error_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = pathlib.Path(tmp) / "sess_err"
            sdir.mkdir()
            (sdir / "session.json").write_text(json.dumps({
                "id": "sess_err", "workspacePaths": ["/work/proj"], "modelId": "claude-sonnet-5.5",
            }))
            msg_file = sdir / "messages.jsonl"
            msg_file.write_text("\n".join([
                json.dumps({"timestamp": "2026-12-16T02:00:00.000Z", "payload": {"type": "user", "content": "hi"}}),
                json.dumps({"timestamp": "2026-12-16T02:00:00.100Z", "payload": {"type": "usage_summary", "elapsedTime": 2500, "status": "error"}}),
            ]) + "\n")
            events = self.mod.parse_kiro_session(msg_file)
        trace = next(e["body"] for e in events if e["type"] == "trace-create")
        gen = next(e["body"] for e in events if e["type"] == "generation-create")
        self.assertEqual(trace["endTime"], "2026-12-16T02:00:02.500000Z")
        self.assertEqual(gen["endTime"], "2026-12-16T02:00:02.500000Z")
        self.assertEqual(gen["level"], "ERROR")
        self.assertIn("error", gen["statusMessage"])
        self.assertNotIn("usage", gen)

    def test_gemini_4_helium_and_expanded_suffix_pricing(self):
        est = self.mod.estimate_cost_usd
        # gemini-4-helium / gemini-helium: 2 / 10 / 0.1
        self.assertAlmostEqual(est("gemini-4-helium", 1_000_000, 100_000, 200_000), 3.02)
        self.assertAlmostEqual(est("gemini-helium", 1_000_000, 100_000, 200_000), 3.02)
        for suffix in ("-minimal", "-max", "-thinking", "-preview", "-latest"):
            self.assertAlmostEqual(est(f"gemini-4-helium{suffix}", 1_000_000, 0, 0), 2.0, msg=suffix)
            self.assertAlmostEqual(est(f"gemini-4-neon{suffix}", 1_000_000, 0, 0), 2.0, msg=suffix)

    def test_review_regressions_redos_otlp_agy_kiro_state_and_cwd(self):
        # 1. O(n) redaction on repeated secret words & machine tokens (no ReDoS)
        t0 = time.monotonic()
        self.mod.redact_text("token_" * 5000 + "x")
        self.mod.redact_text("<" + "token_" * 1500 + "x")
        self.mod.redact_text("machine " * 2000 + "x")
        self.mod.redact_text('\\"' + "token_" * 1500 + "x")
        self.assertLess(time.monotonic() - t0, 1.0)
        # Value prefixed with <REDACTED> must still redact trailing secret
        self.assertNotIn("realpass99", self.mod.redact_text("password=<REDACTED>realpass99"))

        # 2. String-encoded partialSuccess.rejectedSpans must count as failures
        class _FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return b'{"partialSuccess":{"rejectedSpans":"2","errorMessage":"bad"}}'

        class _FakeOpener:
            def open(self, req, timeout=None): return _FakeResp()

        sent, failed = self.mod._post_json_batch(
            "http://example.invalid/api/public/otel/v1/traces", {"resourceSpans": []}, {}, 5, "otlp", opener=_FakeOpener()
        )
        self.assertEqual((sent, failed), (3, 2))

        # 3. generation-create kept separate from span-create; span-update preserves immutable fields & out-of-order startTime
        tid = "11111111111111111111111111111111"
        sid = "2222222222222222"
        payload = self.mod.events_to_otlp_payload([
            {"id": "e1", "type": "trace-create", "timestamp": "2026-12-20T00:00:00Z", "body": {"id": tid, "name": "t"}},
            {"id": "e2", "type": "span-update", "timestamp": "2026-12-20T00:00:10Z", "body": {"id": sid, "traceId": tid, "name": None, "input": None, "endTime": "2026-12-20T00:00:10Z", "output": "done"}},
            {"id": "e3", "type": "span-create", "timestamp": "2026-12-20T00:00:02Z", "body": {"id": sid, "traceId": tid, "name": "orig-span", "input": "orig-in", "startTime": "2026-12-20T00:00:02Z"}},
            {"id": "e4", "type": "generation-create", "timestamp": "2026-12-20T00:00:05Z", "body": {"id": sid, "traceId": tid, "name": "gen", "model": "gpt-5", "startTime": "2026-12-20T00:00:05Z", "endTime": "2026-12-20T00:00:06Z"}},
        ])
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len(spans), 3)
        by_type = {}
        for sp in spans:
            attrs = {a["key"]: a["value"] for a in sp["attributes"]}
            by_type.setdefault(attrs["langfuse.observation.type"]["stringValue"], []).append((sp, attrs))
        self.assertEqual(len(by_type["generation"]), 1)
        merged_sp, merged_attrs = next((s, a) for s, a in by_type["span"] if s["name"] != "t")
        self.assertEqual(merged_sp["name"], "orig-span")
        self.assertEqual(merged_attrs["langfuse.observation.input"]["stringValue"], "orig-in")
        self.assertEqual(merged_attrs["langfuse.observation.output"]["stringValue"], "done")
        self.assertLess(int(merged_sp["startTimeUnixNano"]), int(merged_sp["endTimeUnixNano"]))

        # 4. agy._summarize_tool_results redacts BEFORE 300-char clipping
        from cli_sync.parsers.agy import _summarize_tool_results
        raw_secret = 'prefix api_key="' + ("S" * 350) + '"'
        summ = _summarize_tool_results([{"name": "read", "is_error": False, "output": raw_secret}], capture="sanitized")
        self.assertNotIn("SSSSSS", summ)

        # 5. kiro statusMessage redaction + metadata omission + malformed/huge elapsedTime resilience
        with tempfile.TemporaryDirectory() as tmp:
            sdir = pathlib.Path(tmp) / "sess_bad"
            sdir.mkdir()
            (sdir / "session.json").write_text(json.dumps({"id": "sess_bad", "workspacePaths": ["/work/proj"], "modelId": "claude-sonnet-5.5"}))
            (sdir / "messages.jsonl").write_text("\n".join([
                json.dumps({"timestamp": "2026-12-16T02:00:00.000Z", "payload": {"type": "user", "content": "hi"}}),
                json.dumps({"timestamp": "2026-12-16T02:00:00.100Z", "payload": {"type": "usage_summary", "elapsedTime": "bad", "status": "err api_key=SUPERSECRETTOKEN123"}}),
            ]) + "\n")
            ev_san = self.mod.parse_kiro_session(sdir / "messages.jsonl", capture="sanitized")
            ev_meta = self.mod.parse_kiro_session(sdir / "messages.jsonl", capture="metadata")
            (sdir / "messages.jsonl").write_text("\n".join([
                json.dumps({"timestamp": "2026-12-16T02:00:00.000Z", "payload": {"type": "user", "content": "hi"}}),
                json.dumps({"timestamp": "2026-12-16T02:00:00.100Z", "payload": {"type": "usage_summary", "elapsedTime": 10**20, "status": "error"}}),
            ]) + "\n")
            ev_huge = self.mod.parse_kiro_session(sdir / "messages.jsonl", capture="sanitized")
        gen_san = next(e["body"] for e in ev_san if e["type"] == "generation-create")
        gen_meta = next(e["body"] for e in ev_meta if e["type"] == "generation-create")
        self.assertNotIn("SUPERSECRETTOKEN123", gen_san.get("statusMessage", ""))
        self.assertNotIn("statusMessage", gen_meta)
        self.assertEqual(next(e["body"] for e in ev_huge if e["type"] == "generation-create")["level"], "ERROR")

        # 6. mark_partial clears sig if it equals current file on disk (e.g. --force partial failure)
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "s.jsonl"
            p.write_text("{}\n")
            st = {}
            self.mod.mark_synced(p, st, {"e1": "h1"})
            self.assertFalse(self.mod.needs_sync(p, st))
            self.mod.mark_partial(p, st, {"e2": "h2"})
            self.assertTrue(self.mod.needs_sync(p, st))

        # 7. is_excluded_cwd ignores relative paths and expands ~
        old_env = os.environ.get("LANGFUSE_EXCLUDE_CWDS")
        os.environ["LANGFUSE_EXCLUDE_CWDS"] = "~/scratch-excl,rel-proj"
        try:
            self.assertFalse(self.mod.is_excluded_cwd("rel-proj"))
            self.assertTrue(self.mod.is_excluded_cwd(os.path.expanduser("~/scratch-excl/sub")))
        finally:
            if old_env is None:
                os.environ.pop("LANGFUSE_EXCLUDE_CWDS", None)
            else:
                os.environ["LANGFUSE_EXCLUDE_CWDS"] = old_env

    def test_redact_text_backslash_run_is_linear(self):
        import time

        from cli_sync.common import redact_text

        t0 = time.perf_counter()
        redact_text("\\" * 8000 + "a")
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertLess(elapsed_ms, 500.0, f"redact_text took {elapsed_ms:.1f} ms on backslash run")

    def test_format_status_message_redacts_structured_dicts(self):
        from cli_sync.common import format_status_message

        nested = format_status_message(
            {"credentials": {"host": "db.internal", "val": "topsecret123"}},
            "sanitized",
        )
        self.assertNotIn("db.internal", nested)
        self.assertNotIn("topsecret123", nested)

        quoted = format_status_message(
            {"error": 'password="foo\\"bar_real_secret"'},
            "sanitized",
        )
        self.assertNotIn("bar_real_secret", quoted)

        self.assertIsNone(format_status_message({"error": "secret"}, "metadata"))

    def test_otlp_post_json_batch_fails_closed_on_malformed_rejected_spans(self):
        from cli_sync.otlp import _post_json_batch

        class _Resp:
            status = 200

            def __init__(self, body: str):
                self._body = body

            def read(self):
                return self._body.encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Opener:
            def __init__(self, body: str):
                self._body = body

            def open(self, req, timeout=10):
                return _Resp(self._body)

        for bad_val in (True, "all", 1.5, -1, [], "0_0", "0.0"):
            body = json.dumps({"partialSuccess": {"rejectedSpans": bad_val}})
            s, f = _post_json_batch("http://x/otel", {}, {}, 3, "otlp", opener=_Opener(body))
            self.assertEqual((s, f), (0, 3), f"expected fail-closed for rejectedSpans={bad_val!r}")
        for raw_body in (
            '{"partialSuccess": {"rejectedSpans": Infinity}}',
            '{"partialSuccess": {"rejectedSpans": -Infinity}}',
            '{"partialSuccess": "error"}',
            '{"partialSuccess": [1, 2]}',
        ):
            s, f = _post_json_batch("http://x/otel", {}, {}, 3, "otlp", opener=_Opener(raw_body))
            self.assertEqual((s, f), (0, 3), f"expected fail-closed for {raw_body}")
        for bad_ing in ('{"errors": "boom"}', '{"errors": {"msg": "fail"}}', '{"errors": 1}'):
            s, f = _post_json_batch("http://x/ing", {}, {}, 3, "ingestion", opener=_Opener(bad_ing))
            self.assertEqual((s, f), (0, 3), f"expected fail-closed for {bad_ing}")

    def test_post_events_short_circuits_after_span_batch_failure(self):
        from cli_sync import otlp

        calls = []

        class _Resp:
            def __init__(self, status: int, body: str):
                self.status = status
                self._body = body

            def read(self):
                return self._body.encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Opener:
            def open(self, req, timeout=10):
                calls.append(req.full_url)
                if "otel" in req.full_url:
                    return _Resp(500, "boom")
                return _Resp(200, "{}")

        events = [
            {
                "id": f"e{i}",
                "type": "span-create",
                "timestamp": "2026-12-20T00:00:00Z",
                "body": {
                    "id": f"s{i}",
                    "traceId": "t1",
                    "name": f"span-{i}",
                    "startTime": "2026-12-20T00:00:00Z",
                    "endTime": "2026-12-20T00:00:01Z",
                },
            }
            for i in range(60)
        ]
        events.append({
            "id": "sc1",
            "type": "score-create",
            "timestamp": "2026-12-20T00:00:01Z",
            "body": {"id": "score1", "traceId": "t1", "name": "ok", "value": 1},
        })
        marked = []
        sent, failed = otlp.post_events(
            events,
            {"host": "http://lf", "api_mode": "otel", "public_key": "pk", "secret_key": "sk"},
            opener=_Opener(),
            on_batch_sent=lambda ids: marked.extend(ids),
        )
        self.assertEqual(sent, 0)
        self.assertEqual(failed, 61)
        self.assertEqual(len(calls), 1, f"expected short-circuit after 1st failed batch, got {calls}")
        self.assertEqual(marked, [])

    def test_codex_parser_skips_cache_hit_rate_for_kiro_without_cache_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "codex-kiro.jsonl"
            write_jsonl(p, [
                {
                    "timestamp": "2026-12-20T00:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": "sess-ck", "cwd": "/work/proj", "model_provider": "kiro"},
                },
                {
                    "timestamp": "2026-12-20T00:00:01Z",
                    "type": "turn_context",
                    "payload": {"turn_id": "t1", "model": "gpt-5.6-terra", "cwd": "/work/proj"},
                },
                {
                    "timestamp": "2026-12-20T00:00:02Z",
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                },
                {
                    "timestamp": "2026-12-20T00:00:03Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 1000,
                                "output_tokens": 200,
                                "cached_input_tokens": 0,
                            },
                            "last_token_usage": {
                                "input_tokens": 1000,
                                "output_tokens": 200,
                                "cached_input_tokens": 0,
                            },
                        },
                    },
                },
                {
                    "timestamp": "2026-12-20T00:00:04Z",
                    "type": "response_item",
                    "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hello"}]},
                },
            ])
            evs = self.mod.parse_codex_session(p)
            score_names = {e["body"]["name"] for e in evs if e["type"] == "score-create"}
            self.assertNotIn("cache_hit_rate", score_names)

    def test_redact_text_catches_secrets_after_non_secret_prefixes_and_stays_linear(self):
        cases = [
            ("Error: password=hunter2value", "hunter2value"),
            ("env:API_KEY=hunter2value", "hunter2value"),
            ("DEBUG=\nDB_PASSWORD=hunter2value", "hunter2value"),
            ("cmd: TOK" + "EN=" + "sec" + "ret1234567890", "sec" + "ret1234567890"),
            ("args: --password=hunter2value", "hunter2value"),
            ("log: {password: hunter2value}", "hunter2value"),
            ("Environment:\nDB_PASSWORD=hunter2value", "hunter2value"),
            ('{"error": "password=hunter2value"}', "hunter2value"),
            ('foo="password=hunter2value"', "hunter2value"),
            ('msg: "api_key": "hunter2value"', "hunter2value"),
            ("<log><password>hunter2value</password></log>", "hunter2value"),
            ("name: MESSAGE\nvalue: password=hunter2value", "hunter2value"),
            ("password:\n  hunter2value", "hunter2value"),
            ("password:\n\n  hunter2value", "hunter2value"),
            ("password:\n  c2VjcmV0cGFzc3dvcmQxMg==", "c2VjcmV0"),
            ('{"password":\n  c2VjcmV0cGFzcw==}', "c2VjcmV0"),
            ("password:\n  abc:def123", "abc:def123"),
            ('{"password":\n 12345678}', "12345678"),
        ]
        for raw, secret in cases:
            out = self.mod.redact_text(raw)
            self.assertNotIn(secret, out, f"leaked in {raw!r} -> {out!r}")
        self.assertEqual(
            self.mod.redact_text("API_KEY=\nNODE_ENV=production"),
            "API_KEY=\nNODE_ENV=production",
        )
        self.assertEqual(
            self.mod.redact_text("API_KEY=\n  NODE_ENV=production"),
            "API_KEY=\n  NODE_ENV=production",
        )
        nested = self.mod.redact_text("credentials:\n  username: alice\n  password: hunter2value")
        self.assertIn("username: alice", nested)
        self.assertNotIn("hunter2value", nested)
        for adv in ("a:" * 15_000, "a=" * 15_000, "name: a\nvalue: " * 3_000, "a:\n " * 15_000, "a:" + "\n" * 25_000 + "x"):
            t0 = time.monotonic()
            self.mod.redact_text(adv)
            elapsed_ms = (time.monotonic() - t0) * 1000
            self.assertLess(elapsed_ms, 500, f"adversarial redaction took {elapsed_ms:.1f}ms")

    def test_otel_dedup_updates_in_progress_turn_when_tool_finishes_and_turn_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            sess_id = "sess-inprogress-otel"
            jsonl = root / f"{sess_id}.jsonl"
            state_path = root / "state.json"

            # First snapshot: turn 1 is mid-tool (tool_use emitted, no tool_result or final answer yet)
            rows = [
                {
                    "type": "user", "uuid": "u-1", "sessionId": sess_id, "cwd": "/work/myproj",
                    "timestamp": "2026-12-25T10:00:00Z",
                    "message": {"role": "user", "content": "run checks"},
                },
                {
                    "type": "assistant", "uuid": "a-1", "sessionId": sess_id,
                    "timestamp": "2026-12-25T10:00:01Z",
                    "message": {
                        "id": "m-1", "model": "claude-sonnet-5.5", "role": "assistant",
                        "content": [{"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "pytest"}}],
                        "usage": {"input_tokens": 100, "output_tokens": 20},
                    },
                },
            ]
            write_jsonl(jsonl, rows)

            posted: list[list[dict]] = []

            def fake_post(events, cfg, opener=None, trace_meta_override=None, on_batch_sent=None):
                posted.append(list(events))
                if on_batch_sent:
                    on_batch_sent([e["id"] for e in events if e.get("id")])
                return len(events), 0

            cfg = {"host": "http://localhost:3000", "public_key": "pk-lf-1", "secret_key": "sk-lf-1", "api_mode": "otel", "capture": "sanitized"}
            args = unittest.mock.MagicMock(
                agent="claude", file=str(jsonl), since_hours=0, force=False, dry_run=False,
                capture="sanitized", quiet=True, prune_days=0.0, include_tmp=False,
            )

            with unittest.mock.patch.object(self.mod, "post_events", side_effect=fake_post):
                self.assertEqual(self.mod._run_sync(args, cfg, state_path), 0)
            self.assertEqual(len(posted), 1)
            gen1_id = next(e["id"] for e in posted[0] if e["type"] == "generation-create")

            # Turn 1 finishes: tool fails, assistant emits final reply
            rows.extend([
                {
                    "type": "user", "uuid": "u-tr-1", "sessionId": sess_id, "cwd": "/work/myproj",
                    "timestamp": "2026-12-25T10:00:05Z",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "tu-1", "is_error": True, "content": "pytest failed: 1 error"}],
                    },
                },
                {
                    "type": "assistant", "uuid": "a-2", "sessionId": sess_id,
                    "timestamp": "2026-12-25T10:00:08Z",
                    "message": {
                        "id": "m-2", "model": "claude-sonnet-5.5", "role": "assistant",
                        "content": [{"type": "text", "text": "Tests failed with 1 error."}],
                        "usage": {"input_tokens": 150, "output_tokens": 30},
                    },
                },
            ])
            write_jsonl(jsonl, rows)
            os.utime(jsonl, (time.time() + 10, time.time() + 10))

            with unittest.mock.patch.object(self.mod, "post_events", side_effect=fake_post):
                self.assertEqual(self.mod._run_sync(args, cfg, state_path), 0)
            self.assertEqual(len(posted), 2)
            second = posted[1]
            # Unchanged gen-1 must NOT be re-sent
            self.assertNotIn(gen1_id, [e["id"] for e in second])
            # Updated trace-create MUST be re-sent with final output and endTime
            traces = [e for e in second if e["type"] == "trace-create"]
            self.assertEqual(len(traces), 1)
            self.assertIn("Tests failed with 1 error.", str(traces[0]["body"]["output"]))
            self.assertEqual(traces[0]["body"]["endTime"], "2026-12-25T10:00:08Z")
            # Updated tool span MUST be re-sent with ERROR level and output
            spans = [e for e in second if e["type"] == "span-create"]
            self.assertEqual(len(spans), 1)
            self.assertEqual(spans[0]["body"]["level"], "ERROR")
            self.assertIn("pytest failed", str(spans[0]["body"]["output"]))
            # New gen-2 and updated tool_success_rate=0.0 score MUST be sent
            self.assertEqual(len([e for e in second if e["type"] == "generation-create"]), 1)
            tool_scores = [e for e in second if e["type"] == "score-create" and e["body"]["name"] == "tool_success_rate"]
            self.assertEqual(len(tool_scores), 1)
            self.assertEqual(tool_scores[0]["body"]["value"], 0.0)

            # Third sync after adding turn 2 must NOT re-send any completed turn 1 event
            turn1_trace_id = traces[0]["id"]
            rows.extend([
                {
                    "type": "user", "uuid": "u-2", "sessionId": sess_id, "cwd": "/work/myproj",
                    "timestamp": "2026-12-25T10:01:00Z",
                    "message": {"role": "user", "content": "thanks"},
                },
                {
                    "type": "assistant", "uuid": "a-3", "sessionId": sess_id,
                    "timestamp": "2026-12-25T10:01:02Z",
                    "message": {
                        "id": "m-3", "model": "claude-sonnet-5.5", "role": "assistant",
                        "content": [{"type": "text", "text": "welcome"}],
                        "usage": {"input_tokens": 50, "output_tokens": 10},
                    },
                },
            ])
            write_jsonl(jsonl, rows)
            os.utime(jsonl, (time.time() + 20, time.time() + 20))
            with unittest.mock.patch.object(self.mod, "post_events", side_effect=fake_post):
                self.assertEqual(self.mod._run_sync(args, cfg, state_path), 0)
            self.assertEqual(len(posted), 3)
            self.assertNotIn(turn1_trace_id, [e["id"] for e in posted[2]])

    def test_post_json_batch_rejects_falsy_non_list_ingestion_errors(self):
        from cli_sync.otlp import _post_json_batch

        def make_opener(body_str: str):
            class FakeResp:
                status = 200
                def read(self): return body_str.encode("utf-8")
                def __enter__(self): return self
                def __exit__(self, *a): return False
            class FakeOpener:
                def open(self, req, timeout=10): return FakeResp()
            return FakeOpener()

        for bad_body in ('{"errors": {}}', '{"errors": false}', '{"errors": 0}', '{"errors": ""}'):
            sent, failed = _post_json_batch(
                "http://localhost:3000/api/public/ingestion",
                {"batch": []},
                {"Content-Type": "application/json"},
                3,
                "ingestion",
                opener=make_opener(bad_body),
            )
            self.assertEqual((sent, failed), (0, 3), f"expected failure for {bad_body}")

        for ok_body in ('{"errors": []}', '{"errors": null}', "{}"):
            sent, failed = _post_json_batch(
                "http://localhost:3000/api/public/ingestion",
                {"batch": []},
                {"Content-Type": "application/json"},
                3,
                "ingestion",
                opener=make_opener(ok_body),
            )
            self.assertEqual((sent, failed), (3, 0), f"expected success for {ok_body}")

    def test_append_during_upload_keeps_file_eligible_for_next_sync(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            jsonl = root / "sess-race.jsonl"
            row1 = {
                "type": "user",
                "uuid": "u-race-1",
                "timestamp": "2026-12-28T01:00:00Z",
                "cwd": "/Users/dev/project",
                "message": {"role": "user", "content": "turn 1"},
            }
            row2 = {
                "type": "assistant",
                "uuid": "a-race-1",
                "parentUuid": "u-race-1",
                "timestamp": "2026-12-28T01:00:02Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "reply 1"}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            }
            row3 = {
                "type": "user",
                "uuid": "u-race-2",
                "timestamp": "2026-12-28T01:00:10Z",
                "cwd": "/Users/dev/project",
                "message": {"role": "user", "content": "turn 2 appended mid-upload"},
            }
            write_jsonl(jsonl, [row1, row2])
            state_path = root / "state.json"
            cfg = {"host": "http://localhost:3000", "public_key": "pk", "secret_key": "sk", "capture": "summary"}
            import types
            args = types.SimpleNamespace(
                file=str(jsonl), agent="claude", since_hours=24, force=False, dry_run=False, quiet=True,
                hook_bg=None, prune_days=0, include_tmp=True,
            )

            posted_calls = []

            def fake_post(events, _cfg, trace_meta_override=None, on_batch_sent=None):
                posted_calls.append(events)
                if on_batch_sent:
                    on_batch_sent([str(e["id"]) for e in events if e.get("id")])
                # Simulate the CLI appending a new turn while upload is in flight.
                if len(posted_calls) == 1:
                    write_jsonl(jsonl, [row1, row2, row3])
                    os.utime(jsonl, (time.time() + 10, time.time() + 10))
                return len(events), 0

            with unittest.mock.patch.object(self.mod, "post_events", side_effect=fake_post):
                self.assertEqual(self.mod._run_sync(args, cfg, state_path), 0)

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(
                self.mod.needs_sync(jsonl, saved_state),
                "file modified during upload must remain dirty so appended events are exported on the next sweep",
            )

    def test_redact_text_matches_shared_ts_python_vectors(self):
        vec_path = pathlib.Path(__file__).resolve().parent.parent / "extensions" / "lib" / "redaction.cases.json"
        vectors = json.loads(vec_path.read_text(encoding="utf-8"))["full"]
        for c in vectors:
            raw = "".join(c["parts"])
            self.assertEqual(self.mod.redact_text(raw), c["expected"], f"vector {c['name']}")


if __name__ == "__main__":
    unittest.main()
