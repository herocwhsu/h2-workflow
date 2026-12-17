#!/usr/bin/env python3
"""Incremental, idempotent exporter: Claude Code, Codex CLI, agy & kiro-cli sessions -> Langfuse.

Reads local session transcripts from:
  - Claude Code: ~/.claude/projects/*/*.jsonl (+ <session>/subagents/agent-*.jsonl)
  - Codex CLI:   ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
  - agy:         ~/.gemini/antigravity-cli/conversations/<id>.db (SQLite + protobuf steps)
  - kiro-cli:    ~/.kiro/sessions/<hash>/sess_<id>/messages.jsonl (--agent kiro; credits, no token counts)

Exports deterministic (uuid5) traces, LLM generations, tool spans (with error
status), subagent spans, estimated costs, and `tool_success_rate` scores to
Langfuse's `/api/public/ingestion` REST API (or OTLP `/api/public/otel/v1/traces` when
`LANGFUSE_API_MODE=otel`) using Python stdlib only. Every trace carries a `harness:*` tag.

Usage:
  python3 scripts/sync-cli-sessions.py --since-hours 72
  python3 scripts/sync-cli-sessions.py --agent claude --file /path/to/session.jsonl
  python3 scripts/sync-cli-sessions.py --hook-bg claude   # non-blocking Stop hook
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import json
import math
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

_SCRIPTS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from host_sync.catalog import estimate_cost_usd  # noqa: E402

NAMESPACE = uuid.UUID("c1a0de00-7a9f-4e4e-9b2a-111122223333")
MAX_CHARS = 8000
BATCH_SIZE = 50
HTTP_TIMEOUT_S = 10

SECRET_PATTERNS = (
    re.compile(r"\b(?:sk|pk)-lf-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bsk-(?:ant|proj|live|test)?-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"(Authorization\s*:\s*(?:Bearer|Basic)\s+)[^\s\"']+", re.IGNORECASE),
    re.compile(
        r"\b([A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|PASSWORD|SECRET)\s*=\s*)[^\s\"'`]+",
        re.IGNORECASE,
    ),
    re.compile(
        r'(\\*"[\w-]*(?:api[_-]?key|secret|token|passw(?:or)?d|private[_-]?key|credential|authorization)[\w-]*\\*"\s*:\s*\\*")[^"\\]+',
        re.IGNORECASE,
    ),
)


def det_uuid(key: str) -> str:
    return str(uuid.uuid5(NAMESPACE, key))


def redact_text(text: str) -> str:
    out = text
    for pat in SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(r"\1<REDACTED>", out)
        else:
            out = pat.sub("<REDACTED>", out)
    return out


def clip_text(text: str, max_chars: int = MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n...[truncated {len(text) - max_chars} chars]"


def format_payload(value: Any, capture: str) -> Any:
    if value is None:
        return None
    if capture == "metadata":
        if isinstance(value, str):
            return {"length": len(value)}
        try:
            return {"bytes": len(json.dumps(value, ensure_ascii=False))}
        except Exception:
            return {"type": type(value).__name__}

    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if capture == "sanitized":
        text = redact_text(text)
    return clip_text(text)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _iso_from_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _extract_text_from_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content) if content is not None else ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype in ("text", "input_text", "output_text") and block.get("text"):
                parts.append(str(block["text"]))
    return "\n".join(parts).strip()


def _is_claude_human_prompt(row: dict) -> bool:
    if row.get("type") != "user" or row.get("isSidechain"):
        return False
    msg = row.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        has_non_tool_result = any(
            not (isinstance(b, dict) and b.get("type") == "tool_result")
            for b in content
        )
        return has_non_tool_result and bool(_extract_text_from_blocks(content))
    return False


def _extract_claude_tool_results(row: dict) -> list[dict]:
    if row.get("type") != "user":
        return []
    msg = row.get("message")
    if not isinstance(msg, dict):
        return []
    content = msg.get("content")
    if not isinstance(content, list):
        return []
    results = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id"):
            results.append({
                "tool_use_id": b["tool_use_id"],
                "output": _extract_text_from_blocks(b.get("content")),
                "is_error": bool(b.get("is_error", False)),
                "timestamp": row.get("timestamp"),
            })
    return results


def _merge_claude_assistant_rows(rows: list[dict]) -> list[dict]:
    """Merge multi-block assistant JSONL rows sharing the same message.id."""
    order: list[str] = []
    merged: dict[str, dict] = {}
    for idx, row in enumerate(rows):
        if row.get("type") != "assistant":
            continue
        msg = row.get("message")
        if not isinstance(msg, dict):
            continue
        if str(msg.get("model") or "").strip().lower() == "<synthetic>":
            continue
        msg_id = str(msg.get("id") or row.get("uuid") or f"row-{idx}")
        ts = row.get("timestamp") or _iso_now()
        entry = merged.get(msg_id)
        if entry is None:
            entry = {
                "msg_id": msg_id,
                "model": msg.get("model") or row.get("requestedModel") or "",
                "start_ts": ts,
                "end_ts": ts,
                "texts": [],
                "tool_uses": {},
                "usage": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
                "stop_reason": msg.get("stop_reason"),
            }
            merged[msg_id] = entry
            order.append(msg_id)
        else:
            if ts < entry["start_ts"]:
                entry["start_ts"] = ts
            if ts > entry["end_ts"]:
                entry["end_ts"] = ts
            if msg.get("model"):
                entry["model"] = msg["model"]
            if msg.get("stop_reason"):
                entry["stop_reason"] = msg["stop_reason"]

        usage = msg.get("usage")
        if isinstance(usage, dict):
            entry["usage"]["input"] = max(entry["usage"]["input"], int(usage.get("input_tokens") or 0))
            entry["usage"]["output"] = max(entry["usage"]["output"], int(usage.get("output_tokens") or 0))
            entry["usage"]["cache_read"] = max(
                entry["usage"]["cache_read"], int(usage.get("cache_read_input_tokens") or 0)
            )
            entry["usage"]["cache_write"] = max(
                entry["usage"]["cache_write"], int(usage.get("cache_creation_input_tokens") or 0)
            )

        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            entry["texts"].append(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    entry["texts"].append(str(block["text"]))
                elif btype == "tool_use" and block.get("id"):
                    entry["tool_uses"][block["id"]] = {
                        "id": block["id"],
                        "name": block.get("name") or "unknown",
                        "input": block.get("input"),
                        "start_ts": ts,
                    }
    return [merged[k] for k in order]


def _build_trace_scores(
    prefix: str,
    key: str,
    trace_id: str,
    timestamp: str,
    *,
    turns: int,
    tool_total: int,
    total_in: int,
    total_cache_r: int,
    total_cache_w: int = 0,
) -> list[dict]:
    scores: list[dict] = [
        {
            "id": det_uuid(f"ev:{prefix}:score:turns:{key}"),
            "type": "score-create",
            "timestamp": timestamp,
            "body": {
                "id": det_uuid(f"{prefix}:score:turns:{key}"),
                "traceId": trace_id,
                "name": "turns_per_trace",
                "value": int(turns),
            },
        },
        {
            "id": det_uuid(f"ev:{prefix}:score:tool_calls:{key}"),
            "type": "score-create",
            "timestamp": timestamp,
            "body": {
                "id": det_uuid(f"{prefix}:score:tool_calls:{key}"),
                "traceId": trace_id,
                "name": "tool_calls_per_trace",
                "value": int(tool_total),
            },
        },
    ]
    prompt_tokens = total_in + total_cache_r + total_cache_w
    if prompt_tokens > 0:
        hit_rate = round(min(1.0, max(0.0, total_cache_r / prompt_tokens)), 4)
        scores.append({
            "id": det_uuid(f"ev:{prefix}:score:cache_hit:{key}"),
            "type": "score-create",
            "timestamp": timestamp,
            "body": {
                "id": det_uuid(f"{prefix}:score:cache_hit:{key}"),
                "traceId": trace_id,
                "name": "cache_hit_rate",
                "value": hit_rate,
                "comment": f"{total_cache_r}/{prompt_tokens} prompt tokens cached",
            },
        })
    return scores


def _read_jsonl_rows(path: pathlib.Path) -> list[dict]:
    rows = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def parse_claude_session(main_jsonl: pathlib.Path, capture: str = "sanitized") -> list[dict]:
    rows = _read_jsonl_rows(main_jsonl)
    if not rows:
        return []

    session_id = main_jsonl.stem
    cwd = ""
    git_branch = ""
    is_kiro = False
    is_acp = False

    for r in rows:
        if r.get("sessionId") and session_id == main_jsonl.stem:
            session_id = str(r["sessionId"])
        if r.get("cwd") and not cwd:
            cwd = str(r["cwd"])
        if r.get("gitBranch") and not git_branch:
            git_branch = str(r["gitBranch"])
        if r.get("type") == "api-request-route" and r.get("provider") == "customEndpoint":
            is_kiro = True
            ep = str(r.get("endpoint") or r.get("baseUrl") or r.get("url") or "")
            if ":7789" in ep:
                is_acp = True

    agent_tag = "claude-kiro-acp" if (is_kiro and is_acp) else ("claude-kiro" if is_kiro else "claude")
    provider_prefix = "kiro-claude-acp" if (is_kiro and is_acp) else ("kiro-claude" if is_kiro else "anthropic")
    bridge_tag = "bridge:acp" if (is_kiro and is_acp) else ("bridge:http-gateway" if is_kiro else None)
    project = pathlib.Path(cwd).name if cwd else main_jsonl.parent.name

    # Partition rows into human prompt turns
    turns: list[dict] = []
    current_turn: Optional[dict] = None
    for r in rows:
        if r.get("isSidechain"):
            continue
        if _is_claude_human_prompt(r):
            current_turn = {
                "prompt_uuid": str(r.get("uuid") or len(turns)),
                "prompt_text": _extract_text_from_blocks((r.get("message") or {}).get("content")),
                "start_ts": r.get("timestamp") or _iso_now(),
                "end_ts": r.get("timestamp") or _iso_now(),
                "git_branch": str(r.get("gitBranch") or git_branch),
                "rows": [r],
            }
            turns.append(current_turn)
        elif current_turn is not None:
            current_turn["rows"].append(r)
            if r.get("timestamp") and r["timestamp"] > current_turn["end_ts"]:
                current_turn["end_ts"] = r["timestamp"]

    events: list[dict] = []
    trace_windows: list[tuple[str, str, str]] = []  # (trace_id, start_ts, end_ts)

    for turn in turns:
        trace_id = det_uuid(f"claude:trace:{session_id}:{turn['prompt_uuid']}")
        gens = _merge_claude_assistant_rows(turn["rows"])
        if not gens:
            continue

        tool_results: dict[str, dict] = {}
        for r in turn["rows"]:
            for tr in _extract_claude_tool_results(r):
                tool_results[tr["tool_use_id"]] = tr

        total_in = 0
        total_out = 0
        total_cache_r = 0
        total_cache_w = 0
        total_cost = 0.0
        tool_total = 0
        tool_ok = 0
        last_model = ""
        last_output = ""
        end_ts = turn["start_ts"]

        turn_events: list[dict] = []
        for idx, g in enumerate(gens, 1):
            u = g["usage"]
            model_raw = g["model"] or "unknown"
            model_name = f"{provider_prefix}/{model_raw}"
            last_model = model_name
            cost = estimate_cost_usd(model_raw, u["input"], u["output"], u["cache_read"], u["cache_write"])
            total_in += u["input"]
            total_out += u["output"]
            total_cache_r += u["cache_read"]
            total_cache_w += u["cache_write"]
            total_cost += cost

            out_text = "\n".join(g["texts"]).strip()
            tool_names = [tu["name"] for tu in g["tool_uses"].values()]
            if tool_names:
                suffix = f"[tool_calls: {', '.join(tool_names)}]"
                out_text = f"{out_text}\n{suffix}" if out_text else suffix
            if out_text:
                last_output = out_text
            if g["end_ts"] > end_ts:
                end_ts = g["end_ts"]

            gen_id = det_uuid(f"claude:gen:{session_id}:{g['msg_id']}")
            turn_events.append({
                "id": det_uuid(f"ev:claude:gen:{session_id}:{g['msg_id']}"),
                "type": "generation-create",
                "timestamp": g["end_ts"],
                "body": {
                    "id": gen_id,
                    "traceId": trace_id,
                    "name": f"{agent_tag}:turn-{idx}",
                    "model": model_name,
                    "startTime": g["start_ts"],
                    "endTime": g["end_ts"],
                    "output": format_payload(out_text, capture),
                    "usage": {
                        "input": u["input"],
                        "output": u["output"],
                        "total": u["input"] + u["output"] + u["cache_read"] + u["cache_write"],
                        "unit": "TOKENS",
                        **({"totalCost": cost} if cost > 0 else {}),
                    },
                    "usageDetails": {
                        "input": u["input"],
                        "output": u["output"],
                        "cache_read_input_tokens": u["cache_read"],
                        "cache_creation_input_tokens": u["cache_write"],
                    },
                    "metadata": {
                        "agent": agent_tag,
                        "stopReason": g["stop_reason"],
                        "cache_read": u["cache_read"],
                        "cache_creation": u["cache_write"],
                    },
                },
            })

            for tool_id, tu in g["tool_uses"].items():
                tr = tool_results.get(tool_id)
                is_err = bool(tr and tr["is_error"])
                tool_total += 1
                if not is_err:
                    tool_ok += 1
                t_end = (tr and tr.get("timestamp")) or g["end_ts"]
                if t_end > end_ts:
                    end_ts = t_end
                span_id = det_uuid(f"claude:tool:{session_id}:{tool_id}")
                turn_events.append({
                    "id": det_uuid(f"ev:claude:tool:{session_id}:{tool_id}"),
                    "type": "span-create",
                    "timestamp": t_end,
                    "body": {
                        "id": span_id,
                        "traceId": trace_id,
                        "name": f"tool:{tu['name']}",
                        "startTime": tu["start_ts"],
                        "endTime": t_end,
                        "level": "ERROR" if is_err else "DEFAULT",
                        "input": format_payload(tu.get("input"), capture),
                        "output": format_payload(tr.get("output") if tr else None, capture),
                        "metadata": {
                            "toolName": tu["name"],
                            "toolCallId": tool_id,
                            "isError": is_err,
                        },
                    },
                })

        tags = ["cli-sync", "harness:claude-cli", f"agent:{agent_tag}", f"project:{project}", f"provider:{provider_prefix}"]
        if bridge_tag:
            tags.append(bridge_tag)
        branch = turn["git_branch"]
        if branch:
            tags.append(f"work:{branch}")

        trace_windows.append((trace_id, turn["start_ts"], end_ts))
        events.append({
            "id": det_uuid(f"ev:claude:trace:{session_id}:{turn['prompt_uuid']}"),
            "type": "trace-create",
            "timestamp": turn["start_ts"],
            "body": {
                "id": trace_id,
                "timestamp": turn["start_ts"],
                "name": f"{agent_tag}:{project}",
                "sessionId": session_id,
                "tags": tags,
                "input": format_payload(turn["prompt_text"], capture),
                "output": format_payload(last_output, capture),
                "metadata": {
                    "source": "cli-sync",
                    "agent": agent_tag,
                    "skill_name": f"{agent_tag}:{project}",
                    "model": last_model,
                    "provider": provider_prefix,
                    "project": project,
                    "cwd": cwd,
                    "git_branch": branch,
                    "turns": len(gens),
                    "tool_calls": tool_total,
                    "tool_errors": tool_total - tool_ok,
                    "input_tokens": total_in,
                    "output_tokens": total_out,
                    "cache_read": total_cache_r,
                    "cache_creation": total_cache_w,
                    "cost_usd": round(total_cost, 8),
                },
            },
        })
        events.extend(turn_events)

        if tool_total > 0:
            rate = round(tool_ok / tool_total, 4)
            events.append({
                "id": det_uuid(f"ev:claude:score:tool:{session_id}:{turn['prompt_uuid']}"),
                "type": "score-create",
                "timestamp": end_ts,
                "body": {
                    "id": det_uuid(f"claude:score:tool:{session_id}:{turn['prompt_uuid']}"),
                    "traceId": trace_id,
                    "name": "tool_success_rate",
                    "value": rate,
                    "comment": f"{tool_ok}/{tool_total} tool calls succeeded",
                },
            })
        events.extend(
            _build_trace_scores(
                "claude",
                f"{session_id}:{turn['prompt_uuid']}",
                trace_id,
                end_ts,
                turns=len(gens),
                tool_total=tool_total,
                total_in=total_in,
                total_cache_r=total_cache_r,
                total_cache_w=total_cache_w,
            )
        )

    # Attach subagents from <session_id>/subagents/agent-*.jsonl
    sub_dir = main_jsonl.parent / session_id / "subagents"
    if sub_dir.is_dir():
        for sub_file in sorted(sub_dir.glob("agent-*.jsonl")):
            sub_rows = _read_jsonl_rows(sub_file)
            if not sub_rows:
                continue
            sub_gens = _merge_claude_assistant_rows(sub_rows)
            if not sub_gens:
                continue
            agent_id = str(sub_rows[0].get("agentId") or sub_file.stem)
            sub_start = sub_rows[0].get("timestamp") or sub_gens[0]["start_ts"]
            sub_end = sub_gens[-1]["end_ts"]
            sub_prompt = _extract_text_from_blocks((sub_rows[0].get("message") or {}).get("content"))

            # Link subagent span to the main trace active when the subagent started
            parent_trace_id = trace_windows[-1][0] if trace_windows else det_uuid(f"claude:subtrace:{session_id}:{agent_id}")
            for tid, t_start, t_end in trace_windows:
                if t_start <= sub_start <= t_end:
                    parent_trace_id = tid
                    break

            sub_span_id = det_uuid(f"claude:subagent:{session_id}:{agent_id}")
            sub_tool_results = {}
            for sr in sub_rows:
                for tr in _extract_claude_tool_results(sr):
                    sub_tool_results[tr["tool_use_id"]] = tr

            sub_last_out = ""
            sub_events: list[dict] = []
            for idx, g in enumerate(sub_gens, 1):
                u = g["usage"]
                model_raw = g["model"] or "unknown"
                cost = estimate_cost_usd(model_raw, u["input"], u["output"], u["cache_read"], u["cache_write"])
                out_text = "\n".join(g["texts"]).strip()
                if out_text:
                    sub_last_out = out_text
                gen_id = det_uuid(f"claude:subgen:{session_id}:{agent_id}:{g['msg_id']}")
                sub_events.append({
                    "id": det_uuid(f"ev:claude:subgen:{session_id}:{agent_id}:{g['msg_id']}"),
                    "type": "generation-create",
                    "timestamp": g["end_ts"],
                    "body": {
                        "id": gen_id,
                        "traceId": parent_trace_id,
                        "parentObservationId": sub_span_id,
                        "name": f"subagent:{agent_id}:turn-{idx}",
                        "model": f"{provider_prefix}/{model_raw}",
                        "startTime": g["start_ts"],
                        "endTime": g["end_ts"],
                        "output": format_payload(out_text, capture),
                        "usage": {
                            "input": u["input"],
                            "output": u["output"],
                            "total": u["input"] + u["output"] + u["cache_read"] + u["cache_write"],
                            "unit": "TOKENS",
                            **({"totalCost": cost} if cost > 0 else {}),
                        },
                    },
                })
                for tool_id, tu in g["tool_uses"].items():
                    tr = sub_tool_results.get(tool_id)
                    is_err = bool(tr and tr["is_error"])
                    t_end = (tr and tr.get("timestamp")) or g["end_ts"]
                    sub_events.append({
                        "id": det_uuid(f"ev:claude:subtool:{session_id}:{agent_id}:{tool_id}"),
                        "type": "span-create",
                        "timestamp": t_end,
                        "body": {
                            "id": det_uuid(f"claude:subtool:{session_id}:{agent_id}:{tool_id}"),
                            "traceId": parent_trace_id,
                            "parentObservationId": sub_span_id,
                            "name": f"tool:{tu['name']}",
                            "startTime": tu["start_ts"],
                            "endTime": t_end,
                            "level": "ERROR" if is_err else "DEFAULT",
                            "input": format_payload(tu.get("input"), capture),
                            "output": format_payload(tr.get("output") if tr else None, capture),
                        },
                    })

            events.append({
                "id": det_uuid(f"ev:claude:subagent:{session_id}:{agent_id}"),
                "type": "span-create",
                "timestamp": sub_end,
                "body": {
                    "id": sub_span_id,
                    "traceId": parent_trace_id,
                    "name": f"subagent:{agent_id}",
                    "startTime": sub_start,
                    "endTime": sub_end,
                    "input": format_payload(sub_prompt, capture),
                    "output": format_payload(sub_last_out, capture),
                    "metadata": {
                        "agent_id": agent_id,
                        "turns": len(sub_gens),
                    },
                },
            })
            events.extend(sub_events)

    return events


def _codex_output_is_error(output: Any) -> bool:
    if isinstance(output, dict):
        meta = output.get("metadata") or {}
        if isinstance(meta, dict) and meta.get("exit_code") not in (None, 0):
            return True
        if output.get("error"):
            return True
    text = str(output or "")
    if re.search(r"(?:Command|Process) exited with code [1-9]\d*", text):
        return True
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            meta = parsed.get("metadata") or {}
            if isinstance(meta, dict) and meta.get("exit_code") not in (None, 0):
                return True
    except Exception:
        pass
    return False


def parse_codex_session(jsonl_path: pathlib.Path, capture: str = "sanitized") -> list[dict]:
    rows = _read_jsonl_rows(jsonl_path)
    if not rows:
        return []

    session_id = jsonl_path.stem
    cwd = ""
    model_provider = "openai"
    current_model = ""

    turns: dict[str, dict] = {}
    turn_order: list[str] = []
    active_turn_id = "turn-0"

    def ensure_turn(tid: str, ts: str) -> dict:
        if tid not in turns:
            turns[tid] = {
                "turn_id": tid,
                "start_ts": ts,
                "end_ts": ts,
                "user_text": "",
                "assistant_text": "",
                "duration_ms": None,
                "ttft_ms": None,
                "tools": {},
                "tool_order": [],
                "tool_outputs": {},
                "usage_records": [],
                "model": current_model,
            }
            turn_order.append(tid)
        return turns[tid]

    for r in rows:
        ts = r.get("timestamp") or _iso_now()
        rtype = r.get("type")
        payload = r.get("payload") if isinstance(r.get("payload"), dict) else {}

        if rtype == "session_meta":
            session_id = str(payload.get("id") or payload.get("session_id") or session_id)
            cwd = str(payload.get("cwd") or cwd)
            model_provider = str(payload.get("model_provider") or model_provider)
        elif rtype == "turn_context":
            if payload.get("model"):
                current_model = str(payload["model"])
            if payload.get("turn_id"):
                active_turn_id = str(payload["turn_id"])
                t = ensure_turn(active_turn_id, ts)
                if current_model:
                    t["model"] = current_model
        elif rtype == "event_msg":
            et = payload.get("type")
            if et == "thread_settings_applied":
                ts_cfg = payload.get("thread_settings") or {}
                if ts_cfg.get("model"):
                    current_model = str(ts_cfg["model"])
                    if active_turn_id in turns and not turns[active_turn_id]["model"]:
                        turns[active_turn_id]["model"] = current_model
            elif et == "task_started":
                attr = payload.get("turn_attribution") or {}
                active_turn_id = str(attr.get("turn_id") or payload.get("turn_id") or f"turn-{len(turn_order) + 1}")
                ensure_turn(active_turn_id, ts)
            elif et == "task_complete":
                tid = str(payload.get("turn_id") or active_turn_id)
                t = ensure_turn(tid, ts)
                t["end_ts"] = ts
                if payload.get("last_agent_message"):
                    t["assistant_text"] = str(payload["last_agent_message"])
                if payload.get("duration_ms") is not None:
                    t["duration_ms"] = payload["duration_ms"]
                if payload.get("time_to_first_token_ms") is not None:
                    t["ttft_ms"] = payload["time_to_first_token_ms"]
            elif et == "item_completed":
                tid = str(payload.get("turn_id") or active_turn_id)
                t = ensure_turn(tid, ts)
                item = payload.get("item") or {}
                if item.get("type") == "UserMessage" and not t["user_text"]:
                    t["user_text"] = _extract_text_from_blocks(item.get("content"))
                elif item.get("type") == "AgentMessage" and not t["assistant_text"]:
                    t["assistant_text"] = _extract_text_from_blocks(item.get("content"))
        elif rtype == "response_item":
            pt = payload.get("type")
            t = ensure_turn(active_turn_id, ts)
            t["end_ts"] = max(t["end_ts"], ts)
            if pt == "message":
                role = payload.get("role")
                txt = _extract_text_from_blocks(payload.get("content"))
                if role == "user" and txt and not t["user_text"]:
                    t["user_text"] = txt
                elif role == "assistant" and txt:
                    t["assistant_text"] = txt
            elif pt in ("custom_tool_call", "function_call"):
                call_id = str(payload.get("call_id") or payload.get("id") or f"call-{len(t['tool_order'])}")
                t["tools"][call_id] = {
                    "call_id": call_id,
                    "name": str(payload.get("name") or pt),
                    "input": payload.get("input") if pt == "custom_tool_call" else payload.get("arguments"),
                    "start_ts": ts,
                }
                if call_id not in t["tool_order"]:
                    t["tool_order"].append(call_id)
            elif pt in ("custom_tool_call_output", "function_call_output"):
                call_id = str(payload.get("call_id") or "")
                if call_id:
                    t["tool_outputs"][call_id] = {
                        "output": payload.get("output"),
                        "end_ts": ts,
                    }
        elif rtype == "token_usage_record":
            tid = str(payload.get("turn_id") or active_turn_id)
            t = ensure_turn(tid, ts)
            if payload.get("model"):
                current_model = str(payload["model"])
                t["model"] = current_model
            u = payload.get("usage")
            if isinstance(u, dict):
                t["usage_records"].append({
                    "response_id": str(payload.get("response_id") or f"resp-{len(t['usage_records'])}"),
                    "model": str(payload.get("model") or t["model"] or current_model or "unknown"),
                    "timestamp": ts,
                    "input": int(u.get("input_tokens") or 0),
                    "output": int(u.get("output_tokens") or 0),
                    "cache_read": int(u.get("cached_input_tokens") or 0),
                    "cache_write": int(u.get("cache_write_input_tokens") or 0),
                    "total": int(u.get("total_tokens") or 0),
                })

    agent_tag = "codex-kiro" if model_provider == "kiro" else "codex"
    project = pathlib.Path(cwd).name if cwd else "workspace"
    events: list[dict] = []

    for tid in turn_order:
        t = turns[tid]
        if not (t["user_text"] or t["assistant_text"] or t["tools"] or t["usage_records"]):
            continue

        trace_id = det_uuid(f"codex:trace:{session_id}:{tid}")
        model_raw = t["model"] or current_model or "unknown"
        model_name = f"{model_provider}/{model_raw}"

        total_in = sum(u["input"] for u in t["usage_records"])
        total_out = sum(u["output"] for u in t["usage_records"])
        total_cr = sum(u["cache_read"] for u in t["usage_records"])
        total_cw = sum(u["cache_write"] for u in t["usage_records"])
        total_cost = sum(
            estimate_cost_usd(u["model"], u["input"], u["output"], u["cache_read"], u["cache_write"])
            for u in t["usage_records"]
        )

        tool_total = len(t["tool_order"])
        tool_ok = 0
        sub_events: list[dict] = []

        for idx, u in enumerate(t["usage_records"], 1):
            cost = estimate_cost_usd(u["model"], u["input"], u["output"], u["cache_read"], u["cache_write"])
            end_dt = _parse_iso(u["timestamp"])
            gen_start = t["start_ts"]
            comp_start = None
            if end_dt and t["duration_ms"] and len(t["usage_records"]) == 1:
                st_dt = end_dt - timedelta(milliseconds=float(t["duration_ms"]))
                gen_start = _iso_from_dt(st_dt)
                if t["ttft_ms"] is not None:
                    comp_start = _iso_from_dt(st_dt + timedelta(milliseconds=float(t["ttft_ms"])))
            gen_body: dict[str, Any] = {
                "id": det_uuid(f"codex:gen:{session_id}:{u['response_id']}"),
                "traceId": trace_id,
                "name": f"{agent_tag}:turn-{idx}",
                "model": f"{model_provider}/{u['model']}",
                "startTime": gen_start,
                "endTime": u["timestamp"],
                "output": format_payload(t["assistant_text"], capture) if idx == len(t["usage_records"]) else None,
                "usage": {
                    "input": u["input"],
                    "output": u["output"],
                    "total": u["total"] or (u["input"] + u["output"]),
                    "unit": "TOKENS",
                    **({"totalCost": cost} if cost > 0 else {}),
                },
                "usageDetails": {
                    "input": u["input"],
                    "output": u["output"],
                    "cache_read_input_tokens": u["cache_read"],
                    "cache_creation_input_tokens": u["cache_write"],
                },
            }
            if comp_start:
                gen_body["completionStartTime"] = comp_start
            sub_events.append({
                "id": det_uuid(f"ev:codex:gen:{session_id}:{u['response_id']}"),
                "type": "generation-create",
                "timestamp": u["timestamp"],
                "body": gen_body,
            })

        for call_id in t["tool_order"]:
            tc = t["tools"][call_id]
            out_info = t["tool_outputs"].get(call_id)
            out_val = out_info["output"] if out_info else None
            is_err = _codex_output_is_error(out_val)
            if not is_err:
                tool_ok += 1
            t_end = (out_info and out_info["end_ts"]) or t["end_ts"]
            sub_events.append({
                "id": det_uuid(f"ev:codex:tool:{session_id}:{call_id}"),
                "type": "span-create",
                "timestamp": t_end,
                "body": {
                    "id": det_uuid(f"codex:tool:{session_id}:{call_id}"),
                    "traceId": trace_id,
                    "name": f"tool:{tc['name']}",
                    "startTime": tc["start_ts"],
                    "endTime": t_end,
                    "level": "ERROR" if is_err else "DEFAULT",
                    "input": format_payload(tc.get("input"), capture),
                    "output": format_payload(out_val, capture),
                    "metadata": {"toolName": tc["name"], "callId": call_id, "isError": is_err},
                },
            })

        tags = ["cli-sync", "harness:codex", f"agent:{agent_tag}", f"project:{project}", f"provider:{model_provider}"]
        events.append({
            "id": det_uuid(f"ev:codex:trace:{session_id}:{tid}"),
            "type": "trace-create",
            "timestamp": t["start_ts"],
            "body": {
                "id": trace_id,
                "timestamp": t["start_ts"],
                "name": f"{agent_tag}:{project}",
                "sessionId": session_id,
                "tags": tags,
                "input": format_payload(t["user_text"], capture),
                "output": format_payload(t["assistant_text"], capture),
                "metadata": {
                    "source": "cli-sync",
                    "agent": agent_tag,
                    "skill_name": f"{agent_tag}:{project}",
                    "model": model_name,
                    "provider": model_provider,
                    "project": project,
                    "cwd": cwd,
                    "turns": max(1, len(t["usage_records"])),
                    "tool_calls": tool_total,
                    "tool_errors": tool_total - tool_ok,
                    "input_tokens": total_in,
                    "output_tokens": total_out,
                    "cache_read": total_cr,
                    "cache_creation": total_cw,
                    "cost_usd": round(total_cost, 8),
                    **({"duration_ms": t["duration_ms"]} if t["duration_ms"] is not None else {}),
                    **({"ttft_ms": t["ttft_ms"]} if t["ttft_ms"] is not None else {}),
                },
            },
        })
        events.extend(sub_events)

        if tool_total > 0:
            rate = round(tool_ok / tool_total, 4)
            events.append({
                "id": det_uuid(f"ev:codex:score:tool:{session_id}:{tid}"),
                "type": "score-create",
                "timestamp": t["end_ts"],
                "body": {
                    "id": det_uuid(f"codex:score:tool:{session_id}:{tid}"),
                    "traceId": trace_id,
                    "name": "tool_success_rate",
                    "value": rate,
                    "comment": f"{tool_ok}/{tool_total} tool calls succeeded",
                },
            })
        events.extend(
            _build_trace_scores(
                "codex",
                f"{session_id}:{tid}",
                trace_id,
                t["end_ts"],
                turns=max(1, len(t["usage_records"])),
                tool_total=tool_total,
                # Codex input_tokens already includes cached_input_tokens.
                total_in=max(0, total_in - total_cr),
                total_cache_r=total_cr,
                total_cache_w=total_cw,
            )
        )

    return events


# agy stores steps as protobuf blobs with no published schema. Field numbers below
# were mapped from agy 1.5.x conversation files; anything that fails to decode is skipped.
AGY_STEP_USER = 14
AGY_STEP_MODEL = 15
AGY_STEP_MESSAGE = 101
AGY_STEP_TOOL = 132
AGY_STATUS_ERROR = 7
AGY_PI_BRIDGE_MARKER = b"/.pi/agent/antigravity/bridges/"
AGY_SESSION_INSTRUCTIONS = re.compile(r"^\s*<session_instructions>.*?</session_instructions>\s*", re.DOTALL)


class AgySessionUnreadable(Exception):
    """The agy conversation DB could not be read now (locked, mid-checkpoint); retry later."""


def _pb_varint(buf: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if i >= len(buf) or shift >= 64:
            raise ValueError("bad varint")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if b < 0x80:
            return result, i


def _pb_fields(buf: bytes) -> list[tuple[int, Any]]:
    out: list[tuple[int, Any]] = []
    i = 0
    while i < len(buf):
        key, i = _pb_varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            val, i = _pb_varint(buf, i)
        elif wire == 1:
            val, i = buf[i : i + 8], i + 8
        elif wire == 2:
            n, i = _pb_varint(buf, i)
            if i + n > len(buf):
                raise ValueError("length past end")
            val, i = buf[i : i + n], i + n
        elif wire == 5:
            val, i = buf[i : i + 4], i + 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        if num == 0 or i > len(buf):
            raise ValueError("malformed message")
        out.append((num, val))
    return out


def _pb_get(buf: Any, *path: int) -> Any:
    cur = buf
    for num in path:
        if not isinstance(cur, (bytes, bytearray)):
            return None
        try:
            cur = next((v for f, v in _pb_fields(cur) if f == num), None)
        except ValueError:
            return None
        if cur is None:
            return None
    return cur


def _pb_str(buf: Any, *path: int) -> str:
    val = _pb_get(buf, *path)
    return val.decode("utf-8", errors="replace") if isinstance(val, (bytes, bytearray)) else ""


def _pb_int(buf: Any, *path: int) -> int:
    val = _pb_get(buf, *path)
    return val if isinstance(val, int) else 0


def _pb_ts(buf: Any, *path: int) -> Optional[str]:
    msg = _pb_get(buf, *path)
    sec = _pb_get(msg, 1)
    if not isinstance(sec, int):
        return None
    nanos = _pb_get(msg, 2)
    try:
        dt = datetime.fromtimestamp(sec, tz=timezone.utc)
        if isinstance(nanos, int) and 0 < nanos < 1_000_000_000:
            dt += timedelta(microseconds=nanos // 1000)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _agy_read(db_path: pathlib.Path, immutable: bool) -> tuple[Any, list, list]:
    uri = f"{db_path.resolve().as_uri()}?mode=ro" + ("&immutable=1" if immutable else "")
    db = sqlite3.connect(uri, uri=True)
    try:
        meta_row = db.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        steps = db.execute("SELECT idx, step_type, status, step_payload FROM steps ORDER BY idx").fetchall()
        gen_rows = db.execute("SELECT data FROM gen_metadata").fetchall()
    finally:
        db.close()
    return meta_row, steps, gen_rows


def parse_agy_session(db_path: pathlib.Path, capture: str = "sanitized") -> list[dict]:
    try:
        meta_row, steps, gen_rows = _agy_read(db_path, immutable=False)
    except sqlite3.Error as exc:
        # A closed WAL-mode DB has no -shm, and read-only mode cannot create one.
        # With no -wal there is nothing uncheckpointed, so an immutable read is exact.
        if db_path.with_name(db_path.name + "-wal").exists():
            raise AgySessionUnreadable(str(exc)) from exc
        try:
            meta_row, steps, gen_rows = _agy_read(db_path, immutable=True)
        except sqlite3.Error as exc2:
            raise AgySessionUnreadable(str(exc2)) from exc2

    meta = meta_row[0] if meta_row else b""
    conv_id = db_path.stem
    session_id = _pb_str(meta, 6) or conv_id
    parent_id = _pb_str(meta, 5)
    workspace = _pb_str(meta, 7)
    cwd = workspace[len("file://"):] if workspace.startswith("file://") else workspace
    project = pathlib.Path(cwd).name if cwd else "workspace"

    models: dict[str, str] = {}
    for (data,) in gen_rows:
        resp_id = _pb_str(data, 1, 4, 7)
        model = _pb_str(data, 1, 19)
        if resp_id and model:
            models[resp_id] = model

    turns: list[dict] = []

    def new_turn(key: str, text: str, ts: str) -> dict:
        turn = {"key": key, "input": text, "start_ts": ts, "end_ts": ts, "gens": [], "tools": []}
        turns.append(turn)
        return turn

    current: Optional[dict] = None
    for idx, step_type, status, payload in steps:
        if not isinstance(payload, (bytes, bytearray)):
            continue
        try:
            _pb_fields(payload)
        except ValueError:
            continue
        start_ts = _pb_ts(payload, 5, 1) or (current["end_ts"] if current else None) or _iso_now()
        end_ts = _pb_ts(payload, 5, 8) or start_ts

        if step_type == AGY_STEP_USER:
            if AGY_PI_BRIDGE_MARKER in payload:
                return []
            text = AGY_SESSION_INSTRUCTIONS.sub("", _pb_str(payload, 19, 2))
            current = new_turn(str(idx), text, start_ts)
            continue
        if step_type == AGY_STEP_MESSAGE:
            if current is None and parent_id:
                text = _pb_str(payload, 114, 2, 10, 1) or _pb_str(payload, 114, 1)
                current = new_turn(str(idx), text, start_ts)
            continue
        if step_type not in (AGY_STEP_MODEL, AGY_STEP_TOOL):
            continue
        if current is None:
            current = new_turn(str(idx), "", start_ts)
        current["end_ts"] = max(current["end_ts"], end_ts)

        if step_type == AGY_STEP_MODEL:
            usage = _pb_get(payload, 5, 9)
            resp_id = _pb_str(usage, 7) or f"step-{idx}"
            current["gens"].append({
                "idx": idx,
                "model": models.get(resp_id, "unknown"),
                "start_ts": start_ts,
                "end_ts": end_ts,
                "text": _pb_str(payload, 20, 1),
                "input": _pb_int(usage, 2),
                "output": _pb_int(usage, 3),
                "cache_read": _pb_int(usage, 5),
            })
        else:
            is_err = status == AGY_STATUS_ERROR
            output = (_pb_str(payload, 31, 2) or _pb_str(payload, 31, 3)) if is_err else _pb_str(payload, 140, 2, 1)
            args_raw = _pb_str(payload, 5, 4, 3)
            try:
                args: Any = json.loads(args_raw) if args_raw else None
            except json.JSONDecodeError:
                args = args_raw
            current["tools"].append({
                "idx": idx,
                "call_id": _pb_str(payload, 5, 4, 1) or f"step-{idx}",
                "name": _pb_str(payload, 5, 4, 2) or "unknown",
                "input": args,
                "output": output,
                "is_error": is_err,
                "start_ts": start_ts,
                "end_ts": end_ts,
            })

    agent_tag = "agy"
    provider = "google"
    events: list[dict] = []
    for turn in turns:
        if not (turn["gens"] or turn["tools"]):
            continue
        key = f"{conv_id}:{turn['key']}"
        trace_id = det_uuid(f"agy:trace:{key}")
        last_model = next((g["model"] for g in reversed(turn["gens"]) if g["model"] != "unknown"), "unknown")
        last_output = next((g["text"] for g in reversed(turn["gens"]) if g["text"]), "")
        tool_total = len(turn["tools"])
        tool_errors = sum(1 for t in turn["tools"] if t["is_error"])

        gen_costs = [
            estimate_cost_usd(g["model"], g["input"], g["output"], g["cache_read"], 0)
            for g in turn["gens"]
        ]
        total_cost = round(sum(gen_costs), 8)

        tags = ["cli-sync", "harness:agy", f"agent:{agent_tag}", f"project:{project}", f"provider:{provider}"]
        if parent_id:
            tags.append("agy:subagent")
        events.append({
            "id": det_uuid(f"ev:agy:trace:{key}"),
            "type": "trace-create",
            "timestamp": turn["start_ts"],
            "body": {
                "id": trace_id,
                "timestamp": turn["start_ts"],
                "name": f"{agent_tag}:{project}",
                "sessionId": session_id,
                "tags": tags,
                "input": format_payload(turn["input"], capture),
                "output": format_payload(last_output, capture),
                "metadata": {
                    "source": "cli-sync",
                    "agent": agent_tag,
                    "skill_name": f"{agent_tag}:{project}",
                    "model": f"{provider}/{last_model}",
                    "provider": provider,
                    "project": project,
                    "cwd": cwd,
                    "turns": len(turn["gens"]),
                    "tool_calls": tool_total,
                    "tool_errors": tool_errors,
                    "input_tokens": sum(g["input"] for g in turn["gens"]),
                    "output_tokens": sum(g["output"] for g in turn["gens"]),
                    "cache_read": sum(g["cache_read"] for g in turn["gens"]),
                    "cache_creation": 0,
                    "cost_usd": total_cost,
                    "conversation_id": conv_id,
                    **({"parent_session_id": parent_id} if parent_id else {}),
                },
            },
        })

        for n, (g, cost) in enumerate(zip(turn["gens"], gen_costs), 1):
            events.append({
                "id": det_uuid(f"ev:agy:gen:{conv_id}:{g['idx']}"),
                "type": "generation-create",
                "timestamp": g["end_ts"],
                "body": {
                    "id": det_uuid(f"agy:gen:{conv_id}:{g['idx']}"),
                    "traceId": trace_id,
                    "name": f"{agent_tag}:turn-{n}",
                    "model": f"{provider}/{g['model']}",
                    "startTime": g["start_ts"],
                    "endTime": g["end_ts"],
                    "output": format_payload(g["text"], capture) if g["text"] else None,
                    "usage": {
                        "input": g["input"],
                        "output": g["output"],
                        "total": g["input"] + g["output"],
                        "unit": "TOKENS",
                        **({"totalCost": cost} if cost > 0 else {}),
                    },
                    "usageDetails": {
                        "input": g["input"],
                        "output": g["output"],
                        "cache_read_input_tokens": g["cache_read"],
                    },
                },
            })

        for t in turn["tools"]:
            events.append({
                "id": det_uuid(f"ev:agy:tool:{conv_id}:{t['idx']}"),
                "type": "span-create",
                "timestamp": t["end_ts"],
                "body": {
                    "id": det_uuid(f"agy:tool:{conv_id}:{t['idx']}"),
                    "traceId": trace_id,
                    "name": f"tool:{t['name']}",
                    "startTime": t["start_ts"],
                    "endTime": t["end_ts"],
                    "level": "ERROR" if t["is_error"] else "DEFAULT",
                    "input": format_payload(t["input"], capture),
                    "output": format_payload(t["output"], capture),
                    "metadata": {"toolName": t["name"], "callId": t["call_id"], "isError": t["is_error"]},
                },
            })

        if tool_total > 0:
            ok = tool_total - tool_errors
            events.append({
                "id": det_uuid(f"ev:agy:score:tool:{key}"),
                "type": "score-create",
                "timestamp": turn["end_ts"],
                "body": {
                    "id": det_uuid(f"agy:score:tool:{key}"),
                    "traceId": trace_id,
                    "name": "tool_success_rate",
                    "value": round(ok / tool_total, 4),
                    "comment": f"{ok}/{tool_total} tool calls succeeded",
                },
            })
        events.extend(
            _build_trace_scores(
                "agy",
                key,
                trace_id,
                turn["end_ts"],
                turns=len(turn["gens"]),
                tool_total=tool_total,
                total_in=sum(g["input"] for g in turn["gens"]),
                total_cache_r=sum(g["cache_read"] for g in turn["gens"]),
                total_cache_w=0,
            )
        )

    return events


def parse_kiro_session(path: pathlib.Path, capture: str = "sanitized") -> list[dict]:
    """Parse a native kiro-cli session (~/.kiro/sessions/<hash>/sess_<id>/messages.jsonl)."""
    meta_file = path.with_name("session.json")
    session_meta: dict[str, Any] = {}
    if meta_file.is_file():
        try:
            session_meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            session_meta = {}

    sess_id = str(session_meta.get("id") or path.parent.name)
    workspaces = session_meta.get("workspacePaths") or session_meta.get("rootPaths") or []
    cwd = str(workspaces[0]) if isinstance(workspaces, list) and workspaces else ""
    project = pathlib.Path(cwd).name if cwd else "workspace"
    default_model = str(session_meta.get("modelId") or "unknown")
    session_id = f"kiro-cli:{sess_id}"

    turns: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    for idx, line in enumerate(raw_lines):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        payload = rec.get("payload")
        if not isinstance(payload, dict):
            continue
        ptype = payload.get("type")
        ts = str(rec.get("timestamp") or session_meta.get("createdAt") or _iso_now())

        if ptype == "user":
            if cur is not None:
                turns.append(cur)
            content = str(payload.get("content") or "")
            cur = {
                "idx": len(turns) + 1,
                "start_ts": ts,
                "end_ts": ts,
                "input": content,
                "outputs": [],
                "model": default_model,
                "credits": 0.0,
                "elapsed_ms": 0,
                "status": "success",
            }
        elif ptype == "assistant" and cur is not None:
            text = str(payload.get("content") or "")
            if text:
                cur["outputs"].append(text)
            cur["end_ts"] = ts
        elif ptype == "usage_summary" and cur is not None:
            cur["end_ts"] = ts
            cur["elapsed_ms"] = int(payload.get("elapsedTime") or cur["elapsed_ms"] or 0)
            cur["status"] = str(payload.get("status") or cur["status"])
            for s in payload.get("promptTurnSummaries") or []:
                if isinstance(s, dict) and s.get("unit") == "credit":
                    try:
                        cur["credits"] += float(s.get("usage") or 0.0)
                    except (TypeError, ValueError):
                        pass

    if cur is not None:
        turns.append(cur)

    events: list[dict] = []
    for t in turns:
        if not t["outputs"] and not t["input"]:
            continue
        key = f"{sess_id}:{t['idx']}"
        trace_id = det_uuid(f"kiro:trace:{key}")
        model = t["model"] or default_model
        family = "claude" if "claude" in model.lower() else ("gpt" if "gpt" in model.lower() else "other")
        agent_tag = f"kiro-cli:{family}"
        out_text = "\n".join(t["outputs"])
        tags = [
            "cli-sync",
            "harness:kiro-cli",
            f"agent:{agent_tag}",
            f"project:{project}",
            "provider:kiro-cli",
            "bridge:kiro-cli",
        ]
        events.append({
            "id": det_uuid(f"ev:kiro:trace:{key}"),
            "type": "trace-create",
            "timestamp": t["start_ts"],
            "body": {
                "id": trace_id,
                "timestamp": t["start_ts"],
                "name": f"{agent_tag}:{project}",
                "sessionId": session_id,
                "tags": tags,
                "input": format_payload(t["input"], capture),
                "output": format_payload(out_text, capture),
                "metadata": {
                    "source": "cli-sync",
                    "harness": "kiro-cli",
                    "agent": agent_tag,
                    "model": f"kiro-cli/{model}",
                    "provider": "kiro-cli",
                    "project": project,
                    "cwd": cwd,
                    "turns": max(1, len(t["outputs"])),
                    "credits": round(t["credits"], 6),
                    "elapsed_ms": t["elapsed_ms"],
                    "status": t["status"],
                },
            },
        })
        events.append({
            "id": det_uuid(f"ev:kiro:gen:{key}"),
            "type": "generation-create",
            "timestamp": t["end_ts"],
            "body": {
                "id": det_uuid(f"kiro:gen:{key}"),
                "traceId": trace_id,
                "name": f"{agent_tag}:turn-{t['idx']}",
                "model": f"kiro-cli/{model}",
                "startTime": t["start_ts"],
                "endTime": t["end_ts"],
                "input": format_payload(t["input"], capture),
                "output": format_payload(out_text, capture) if out_text else None,
                "metadata": {
                    "credits": round(t["credits"], 6),
                    "elapsed_ms": t["elapsed_ms"],
                    "status": t["status"],
                },
            },
        })
        events.extend(
            _build_trace_scores(
                "kiro",
                key,
                trace_id,
                t["end_ts"],
                turns=max(1, len(t["outputs"])),
                tool_total=0,
                total_in=0,
                total_cache_r=0,
                total_cache_w=0,
            )
        )

    return events


def load_langfuse_config() -> dict[str, str]:
    env_file = pathlib.Path(os.getenv("PI_CODING_AGENT_DIR", str(pathlib.Path.home() / ".pi" / "agent"))) / "langfuse.env"
    file_vars: dict[str, str] = {}
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            file_vars[k.strip()] = v.strip().strip("\"'")

    host = (
        os.getenv("LANGFUSE_HOST")
        or os.getenv("LANGFUSE_BASE_URL")
        or file_vars.get("LANGFUSE_HOST")
        or file_vars.get("LANGFUSE_BASE_URL")
        or "http://localhost:3000"
    ).strip().rstrip("/")
    pk = (os.getenv("LANGFUSE_PUBLIC_KEY") or file_vars.get("LANGFUSE_PUBLIC_KEY") or "").strip()
    sk = (os.getenv("LANGFUSE_SECRET_KEY") or file_vars.get("LANGFUSE_SECRET_KEY") or "").strip()
    cf_id = (os.getenv("CF_ACCESS_CLIENT_ID") or file_vars.get("CF_ACCESS_CLIENT_ID") or "").strip()
    cf_secret = (os.getenv("CF_ACCESS_CLIENT_SECRET") or file_vars.get("CF_ACCESS_CLIENT_SECRET") or "").strip()
    raw_mode = (os.getenv("LANGFUSE_API_MODE") or file_vars.get("LANGFUSE_API_MODE") or "ingestion").strip().lower()
    api_mode = "otel" if raw_mode in ("otel", "v4") else "ingestion"
    capture = (os.getenv("LANGFUSE_CAPTURE") or file_vars.get("LANGFUSE_CAPTURE") or "sanitized").strip().lower()
    if capture not in ("metadata", "sanitized", "full"):
        capture = "sanitized"
    return {
        "host": host,
        "public_key": pk,
        "secret_key": sk,
        "cf_client_id": cf_id,
        "cf_client_secret": cf_secret,
        "api_mode": api_mode,
        "capture": capture,
    }


def _to_hex_id(raw: Any, length: int) -> str:
    clean = re.sub(r"[^0-9a-f]", "", str(raw or "").lower())
    if len(clean) >= length:
        return clean[:length]
    return (clean + uuid.uuid4().hex)[:length]


def _iso_to_unix_nano(raw: Any) -> str:
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return str(int(dt.timestamp() * 1_000_000_000))
        except ValueError:
            pass
    return str(int(time.time() * 1_000_000_000))


def _otlp_attr(key: str, value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, list):
        return {"key": key, "value": {"arrayValue": {"values": [{"stringValue": str(v)} for v in value]}}}
    s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"key": key, "value": {"stringValue": s}}


def events_to_otlp_payload(events: list[dict[str, Any]], service_name: str = "pi-workflow-cli") -> dict[str, Any] | None:
    trace_meta: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.get("type") == "trace-create":
            b = ev.get("body") or {}
            tid = str(b.get("id") or "")
            if tid:
                trace_meta[tid] = {**trace_meta.get(tid, {}), **b}

    spans: list[dict[str, Any]] = []
    for raw_tid, b in trace_meta.items():
        trace_id = _to_hex_id(raw_tid, 32)
        root_span_id = _to_hex_id(raw_tid, 16)
        attrs: list[dict[str, Any]] = []
        for k, v in (
            ("langfuse.observation.type", "span"),
            ("langfuse.trace.name", b.get("name")),
            ("langfuse.session.id", b.get("sessionId")),
            ("langfuse.trace.tags", b.get("tags") if b.get("tags") else None),
            ("langfuse.trace.input", b.get("input")),
            ("langfuse.trace.output", b.get("output")),
        ):
            a = _otlp_attr(k, v)
            if a:
                attrs.append(a)
        for mk, mv in (b.get("metadata") or {}).items():
            a = _otlp_attr(f"langfuse.trace.metadata.{mk}", mv)
            if a:
                attrs.append(a)
        ts_ns = _iso_to_unix_nano(b.get("timestamp"))
        spans.append({
            "traceId": trace_id,
            "spanId": root_span_id,
            "name": str(b.get("name") or "cli:trace"),
            "kind": 1,
            "startTimeUnixNano": ts_ns,
            "endTimeUnixNano": ts_ns,
            "attributes": attrs,
        })

    for ev in events:
        etype = ev.get("type")
        if etype not in ("generation-create", "span-create", "span-update"):
            continue
        b = ev.get("body") or {}
        raw_tid = str(b.get("traceId") or "")
        if not raw_tid:
            continue
        trace_id = _to_hex_id(raw_tid, 32)
        span_id = _to_hex_id(b.get("id") or ev.get("id"), 16)
        parent_raw = b.get("parentObservationId")
        parent_span_id = _to_hex_id(parent_raw, 16) if parent_raw else (_to_hex_id(raw_tid, 16) if raw_tid in trace_meta else None)
        is_gen = etype == "generation-create"
        attrs = []
        for k, v in (
            ("langfuse.observation.type", "generation" if is_gen else "span"),
            ("langfuse.observation.model.name", b.get("model")),
            ("langfuse.observation.level", b.get("level")),
            ("langfuse.observation.input", b.get("input")),
            ("langfuse.observation.output", b.get("output")),
        ):
            a = _otlp_attr(k, v)
            if a:
                attrs.append(a)
        usage_details = b.get("usageDetails")
        usage = b.get("usage")
        if isinstance(usage_details, dict) and usage_details:
            a = _otlp_attr("langfuse.observation.usage_details", json.dumps(usage_details))
            if a:
                attrs.append(a)
        elif isinstance(usage, dict):
            u_clean = {k: usage[k] for k in ("input", "output") if isinstance(usage.get(k), int)}
            if u_clean:
                a = _otlp_attr("langfuse.observation.usage_details", json.dumps(u_clean))
                if a:
                    attrs.append(a)
        if isinstance(usage, dict) and isinstance(usage.get("totalCost"), (int, float)):
            a = _otlp_attr("langfuse.observation.cost_details", json.dumps({"total": usage["totalCost"]}))
            if a:
                attrs.append(a)
        for mk, mv in (b.get("metadata") or {}).items():
            a = _otlp_attr(f"langfuse.observation.metadata.{mk}", mv)
            if a:
                attrs.append(a)
        start_ns = _iso_to_unix_nano(b.get("startTime") or ev.get("timestamp"))
        end_ns = _iso_to_unix_nano(b.get("endTime") or b.get("startTime") or ev.get("timestamp"))
        span_obj: dict[str, Any] = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": str(b.get("name") or etype),
            "kind": 1,
            "startTimeUnixNano": start_ns,
            "endTimeUnixNano": end_ns,
            "attributes": attrs,
        }
        if parent_span_id and parent_span_id != span_id:
            span_obj["parentSpanId"] = parent_span_id
        spans.append(span_obj)

    if not spans:
        return None
    return {
        "resourceSpans": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service_name}}]},
            "scopeSpans": [{"scope": {"name": "pi-workflow/sync-cli-sessions"}, "spans": spans}],
        }]
    }


def build_http_headers(cfg: dict[str, str]) -> dict[str, str]:
    auth = base64.b64encode(f"{cfg['public_key']}:{cfg['secret_key']}".encode("utf-8")).decode("ascii")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Basic {auth}",
        "User-Agent": "pi-workflow/1.0",
    }
    if cfg.get("cf_client_id") and cfg.get("cf_client_secret"):
        headers["CF-Access-Client-Id"] = cfg["cf_client_id"]
        headers["CF-Access-Client-Secret"] = cfg["cf_client_secret"]
    return headers


def state_path_for_host(agent_dir: pathlib.Path, host: str) -> pathlib.Path:
    norm = host.strip().rstrip("/").lower()
    if norm in ("http://localhost:3000", "http://127.0.0.1:3000"):
        return agent_dir / "cli-sync-state.json"
    slug = re.sub(r"[^a-z0-9.-]+", "-", norm.split("://", 1)[-1]).strip("-")[:48] or "remote"
    return agent_dir / f"cli-sync-state.{slug}.json"


def chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _file_signature(path: pathlib.Path) -> list[int]:
    st = path.stat()
    sig = [st.st_mtime_ns, st.st_size]
    wal = path.with_name(path.name + "-wal")
    try:
        wst = wal.stat()
    except FileNotFoundError:
        wst = None
    if wst is not None and wst.st_size > 0:
        # SQLite rewrites a WAL in place after a checkpoint, so size alone can stay flat.
        # An empty WAL's mtime is ignored: agy touches it on every open.
        sig.extend([wst.st_mtime_ns, wst.st_size])
    sub_dir = path.parent / path.stem / "subagents"
    if sub_dir.is_dir():
        sub_files = sorted(sub_dir.glob("agent-*.jsonl"))
        sig.append(len(sub_files))
        sig.append(max((f.stat().st_mtime_ns for f in sub_files), default=0))
    return sig


def needs_sync(path: pathlib.Path, state: dict[str, Any]) -> bool:
    if not path.is_file():
        return False
    return state.get(str(path)) != _file_signature(path)


def mark_synced(path: pathlib.Path, state: dict[str, Any]) -> None:
    if path.is_file():
        state[str(path)] = _file_signature(path)


BACKOFF_BASE_SECS = 3600
BACKOFF_MAX_SECS = 86400


def backoff_delay_secs(consecutive_failures: int) -> int:
    """Exponential backoff in seconds: 1h, 2h, 4h, 8h, 16h, capped at 24h."""
    return min(BACKOFF_BASE_SECS * (2 ** max(consecutive_failures - 1, 0)), BACKOFF_MAX_SECS)


def is_backoff_active(state: dict[str, Any], now: float | None = None) -> tuple[bool, float]:
    entry = state.get("_backoff")
    if not isinstance(entry, dict):
        return False, 0.0
    next_retry = entry.get("next_retry_at")
    if not isinstance(next_retry, (int, float)) or not math.isfinite(next_retry):
        return False, 0.0
    cur = time.time() if now is None else now
    remaining = float(next_retry) - cur
    # Guard against clock jumps that could otherwise lock out retries for > 24h.
    if remaining <= 0 or remaining > BACKOFF_MAX_SECS:
        return False, 0.0
    return True, remaining


def next_backoff_entry(state: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    prev = state.get("_backoff")
    failures = 0
    if isinstance(prev, dict):
        try:
            failures = max(0, int(prev.get("consecutive_failures", 0)))
        except (TypeError, ValueError):
            failures = 0
    failures += 1
    cur = time.time() if now is None else now
    delay = backoff_delay_secs(failures)
    return {
        "consecutive_failures": failures,
        "delay_secs": delay,
        "next_retry_at": cur + delay,
    }


def _effective_mtime(agent: str, path: pathlib.Path) -> float:
    mtime = path.stat().st_mtime
    if agent == "agy":
        try:
            wst = path.with_name(path.name + "-wal").stat()
            if wst.st_size > 0:
                mtime = max(mtime, wst.st_mtime)
        except FileNotFoundError:
            pass
    elif agent == "claude":
        sub_dir = path.parent / path.stem / "subagents"
        if sub_dir.is_dir() and not sub_dir.is_symlink():
            for sf in sub_dir.glob("agent-*.jsonl"):
                try:
                    mtime = max(mtime, sf.stat().st_mtime)
                except OSError:
                    pass
    return mtime


def _prune_candidates(kind: str, root: pathlib.Path) -> list[tuple[pathlib.Path, pathlib.Path | None]]:
    if kind == "kiro":
        return [(p, p.parent) for p in sorted(root.glob("*/sess_*/messages.jsonl"))]
    if kind == "claude":
        return [(p, None) for p in sorted(root.glob("*/*.jsonl"))]
    if kind == "codex":
        return [(p, None) for p in sorted(root.rglob("rollout-*.jsonl"))]
    return [(p, None) for p in sorted(root.glob("*.db"))]


def _delete_session(
    kind: str,
    path: pathlib.Path,
    parent_dir: pathlib.Path | None,
    root_resolved: pathlib.Path,
) -> bool:
    try:
        if kind == "kiro" and parent_dir is not None:
            shutil.rmtree(parent_dir, ignore_errors=True)
            return not parent_dir.exists()
        if kind == "claude":
            path.unlink(missing_ok=True)
            if path.exists():
                return False
            sub_root = path.parent / path.stem
            if sub_root.is_dir() and not sub_root.is_symlink():
                if sub_root.resolve().is_relative_to(root_resolved):
                    shutil.rmtree(sub_root, ignore_errors=True)
            return True
        if kind == "codex":
            path.unlink(missing_ok=True)
            return not path.exists()
        # agy
        for suffix in ("", "-wal", "-shm"):
            side = path.with_name(path.name + suffix)
            if side.is_file() and not side.is_symlink():
                side.unlink(missing_ok=True)
        return not path.exists()
    except OSError:
        return False


def prune_synced_sessions(
    agent: str,
    state: dict[str, Any],
    max_age_days: float,
    roots: dict[str, pathlib.Path] | None = None,
    now: float | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Delete local session files already synced to Langfuse and older than max_age_days.

    Missing agent directories on hosts that don't install all CLIs are silently skipped.
    """
    if not math.isfinite(max_age_days) or max_age_days <= 0:
        return []
    home = pathlib.Path.home()
    default_roots = {
        "claude": home / ".claude" / "projects",
        "codex": home / ".codex" / "sessions",
        "agy": home / ".gemini" / "antigravity-cli" / "conversations",
        "kiro": home / ".kiro" / "sessions",
    }
    if roots:
        default_roots.update(roots)

    cur = time.time() if now is None else now
    cutoff = cur - max_age_days * 86400.0
    targets = ("claude", "codex", "agy", "kiro") if agent == "all" else (agent,)
    pruned: list[str] = []

    for kind in targets:
        root_cfg = default_roots.get(kind)
        if not root_cfg or not root_cfg.is_dir():
            continue
        root_resolved = root_cfg.resolve()

        for path, parent_dir in _prune_candidates(kind, root_cfg):
            if path.is_symlink() or not path.is_file():
                continue
            if parent_dir is not None and (parent_dir.is_symlink() or not parent_dir.is_dir()):
                continue
            try:
                if not path.resolve().is_relative_to(root_resolved):
                    continue
                if parent_dir is not None and not parent_dir.resolve().is_relative_to(root_resolved):
                    continue
            except OSError:
                continue
            # Never recycle a session whose latest contents are not yet synced.
            if needs_sync(path, state):
                continue
            try:
                if _effective_mtime(kind, path) >= cutoff:
                    continue
            except OSError:
                continue

            if not dry_run:
                # Re-verify signature immediately before delete to narrow the write/delete window.
                if needs_sync(path, state):
                    continue
                if not _delete_session(kind, path, parent_dir, root_resolved):
                    continue
            pruned.append(str(path))
    return pruned


def save_state(
    state_path: pathlib.Path,
    updates: dict[str, Any],
    deletes: set[str] | None = None,
    prune_missing: bool = False,
    clear_backoff_matching: float | None = None,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with open(state_path.with_name(state_path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current: dict[str, Any] = {}
        if state_path.is_file():
            try:
                current = json.loads(state_path.read_text(encoding="utf-8"))
            except Exception:
                current = {}
        if prune_missing:
            for k in list(current.keys()):
                if not k.startswith("_") and not pathlib.Path(k).exists():
                    current.pop(k, None)
        if clear_backoff_matching is not None:
            b = current.get("_backoff")
            if isinstance(b, dict):
                nr = b.get("next_retry_at")
                if not isinstance(nr, (int, float)) or nr == clear_backoff_matching or nr <= time.time():
                    current.pop("_backoff", None)
        for k in deletes or ():
            current.pop(k, None)
        current.update(updates)
        tmp = state_path.with_name(state_path.name + ".tmp")
        tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, state_path)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _post_json_batch(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    batch_len: int,
    kind: str,
) -> tuple[int, int]:
    """POST one batch; rejects redirects and counts HTTP 207 / OTLP partialSuccess rejections as failures."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=HTTP_TIMEOUT_S) as resp:
            if resp.status >= 300:
                return 0, batch_len
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return batch_len, 0
            try:
                data = json.loads(raw)
            except ValueError:
                # HTML login/error page masquerading as 200
                return 0, batch_len
            if not isinstance(data, dict):
                return 0, batch_len
            if kind == "ingestion":
                errs = data.get("errors")
                if isinstance(errs, list) and errs:
                    n_err = min(len(errs), batch_len)
                    return batch_len - n_err, n_err
            elif kind == "otlp":
                partial = data.get("partialSuccess")
                if isinstance(partial, dict):
                    rejected = partial.get("rejectedSpans")
                    if isinstance(rejected, int) and rejected > 0:
                        n_err = min(rejected, batch_len)
                        return batch_len - n_err, n_err
            return batch_len, 0
    except Exception:
        return 0, batch_len


def post_events(events: list[dict], cfg: dict[str, str]) -> tuple[int, int]:
    if not events:
        return 0, 0
    headers = build_http_headers(cfg)
    sent = 0
    failed = 0
    if cfg.get("api_mode") == "otel":
        non_scores = [e for e in events if e.get("type") != "score-create"]
        scores = []
        for e in events:
            if e.get("type") == "score-create":
                b = dict(e.get("body") or {})
                if b.get("traceId"):
                    b["traceId"] = _to_hex_id(b["traceId"], 32)
                scores.append({**e, "body": b})

        otel_headers = {**headers, "x-langfuse-ingestion-version": "4"}
        for batch in chunked(non_scores, BATCH_SIZE):
            payload = events_to_otlp_payload(batch)
            if not payload:
                continue
            s, f = _post_json_batch(
                f"{cfg['host']}/api/public/otel/v1/traces", payload, otel_headers, len(batch), "otlp"
            )
            sent += s
            failed += f

        for batch in chunked(scores, BATCH_SIZE):
            s, f = _post_json_batch(
                f"{cfg['host']}/api/public/ingestion", {"batch": batch}, headers, len(batch), "ingestion"
            )
            sent += s
            failed += f
        return sent, failed

    for batch in chunked(events, BATCH_SIZE):
        s, f = _post_json_batch(
            f"{cfg['host']}/api/public/ingestion", {"batch": batch}, headers, len(batch), "ingestion"
        )
        sent += s
        failed += f
    return sent, failed


def discover_files(agent: str, since_hours: float) -> list[tuple[str, pathlib.Path]]:
    cutoff = time.time() - (since_hours * 3600.0) if since_hours > 0 else 0.0
    found: list[tuple[str, pathlib.Path]] = []
    if agent in ("all", "claude"):
        claude_root = pathlib.Path.home() / ".claude" / "projects"
        if claude_root.is_dir():
            for p in claude_root.glob("*/*.jsonl"):
                if p.stat().st_mtime >= cutoff:
                    found.append(("claude", p))
    if agent in ("all", "codex"):
        codex_root = pathlib.Path.home() / ".codex" / "sessions"
        if codex_root.is_dir():
            for p in codex_root.rglob("rollout-*.jsonl"):
                if p.stat().st_mtime >= cutoff:
                    found.append(("codex", p))
    if agent in ("all", "agy"):
        agy_root = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "conversations"
        if agy_root.is_dir():
            for p in agy_root.glob("*.db"):
                try:
                    wst = p.with_name(p.name + "-wal").stat()
                    wal_mtime = wst.st_mtime if wst.st_size > 0 else 0.0
                except FileNotFoundError:
                    wal_mtime = 0.0
                mtime = max(p.stat().st_mtime, wal_mtime)
                if mtime >= cutoff:
                    found.append(("agy", p))
    if agent in ("all", "kiro"):
        kiro_root = pathlib.Path.home() / ".kiro" / "sessions"
        if kiro_root.is_dir():
            for p in kiro_root.glob("*/sess_*/messages.jsonl"):
                if p.stat().st_mtime >= cutoff:
                    found.append(("kiro", p))
    found.sort(key=lambda item: item[1].stat().st_mtime)
    return found


def _parse_prune_days_env(default: str = "30") -> str:
    raw = os.getenv("LANGFUSE_PRUNE_DAYS", default).strip()
    if not raw:
        return default
    try:
        val = float(raw)
        if math.isfinite(val) and val >= 0:
            return raw
    except ValueError:
        pass
    return default


def run_hook_background(agent: str) -> int:
    # Drain stdin so hooks that pipe JSON payloads don't hit SIGPIPE.
    try:
        if not sys.stdin.isatty():
            sys.stdin.read()
    except Exception:
        pass

    prune_days = _parse_prune_days_env("30")
    cmd = [
        sys.executable,
        str(pathlib.Path(__file__).resolve()),
        "--agent",
        agent,
        "--since-hours",
        "168",
        "--prune-days",
        prune_days,
        "--quiet",
    ]

    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass
    if agent == "agy":
        print("{}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Claude Code, Codex CLI, agy & kiro-cli sessions into Langfuse")
    parser.add_argument("--agent", choices=("all", "claude", "codex", "agy", "kiro"), default="all")
    parser.add_argument("--file", help="Sync a single session file (.jsonl, or agy .db)")
    parser.add_argument("--since-hours", type=float, default=24.0, help="Look back N hours (0 = all)")
    parser.add_argument("--force", action="store_true", help="Ignore incremental sync state")
    parser.add_argument("--dry-run", action="store_true", help="Parse and count events without sending")
    parser.add_argument("--capture", choices=("metadata", "sanitized", "full"))
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument(
        "--prune-days",
        type=float,
        default=0.0,
        help="Delete already-synced local sessions (for --agent) older than N days (0 = disabled)",
    )
    parser.add_argument("--hook-bg", choices=("claude", "codex", "agy", "kiro"), help="Spawn detached background sync from CLI Stop/SessionEnd hook")
    args = parser.parse_args()

    if args.hook_bg:
        return run_hook_background(args.hook_bg)

    if not math.isfinite(args.prune_days) or args.prune_days < 0:
        print(f"invalid --prune-days: {args.prune_days}", file=sys.stderr)
        return 2

    if os.getenv("LANGFUSE_DISABLE") == "1":
        return 0

    cfg = load_langfuse_config()
    if args.capture:
        cfg["capture"] = args.capture

    if not args.dry_run and not (cfg["public_key"].startswith("pk-lf-") and cfg["secret_key"].startswith("sk-lf-")):
        if not args.quiet:
            print("Langfuse credentials not configured (~/.pi/agent/langfuse.env).", file=sys.stderr)
        return 0

    agent_dir = pathlib.Path(os.getenv("PI_CODING_AGENT_DIR", str(pathlib.Path.home() / ".pi" / "agent")))
    state_path = state_path_for_host(agent_dir, cfg["host"])

    run_lock_fh = None
    if not args.dry_run:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        run_lock_path = state_path.with_name(state_path.name + ".run.lock")
        try:
            run_lock_fh = open(run_lock_path, "w")
            fcntl.flock(run_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if run_lock_fh is not None:
                run_lock_fh.close()
            return 0
        except OSError:
            if run_lock_fh is not None:
                run_lock_fh.close()
                run_lock_fh = None

    try:
        return _run_sync(args, cfg, state_path)
    finally:
        if run_lock_fh is not None:
            try:
                fcntl.flock(run_lock_fh, fcntl.LOCK_UN)
                run_lock_fh.close()
            except OSError:
                pass


def _run_sync(args: argparse.Namespace, cfg: dict[str, str], state_path: pathlib.Path) -> int:
    state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            state = {}

    prior_backoff_at: float | None = None
    if isinstance(state.get("_backoff"), dict):
        nr = state["_backoff"].get("next_retry_at")
        if isinstance(nr, (int, float)) and math.isfinite(nr):
            prior_backoff_at = float(nr)

    if not args.force and not args.dry_run:
        active, remaining = is_backoff_active(state)
        if active:
            if args.prune_days > 0:
                pruned = set(prune_synced_sessions(args.agent, state, args.prune_days, dry_run=False))
                if pruned:
                    try:
                        save_state(state_path, {}, deletes=pruned, prune_missing=True)
                    except Exception:
                        pass
            if not args.quiet:
                print(
                    f"[sync-cli-sessions] backoff active after prior failures; "
                    f"next retry in {int(remaining // 60)}m (use --force to override)",
                    file=sys.stderr,
                )
            return 0

    if args.file:
        target = pathlib.Path(args.file).expanduser()
        if args.agent != "all":
            agent = args.agent
        elif target.suffix == ".db":
            agent = "agy"
        elif ".kiro" in str(target):
            agent = "kiro"
        else:
            agent = "codex" if ".codex" in str(target) else "claude"
        items = [(agent, target)] if target.is_file() else []
    else:
        items = discover_files(args.agent, args.since_hours)

    total_files = 0
    total_events = 0
    total_sent = 0
    total_failed = 0
    upload_failed = 0
    synced: dict[str, Any] = {}

    for agent, path in items:
        if not args.force and not needs_sync(path, state):
            continue
        parsers = {
            "claude": parse_claude_session,
            "codex": parse_codex_session,
            "agy": parse_agy_session,
            "kiro": parse_kiro_session,
        }
        try:
            events = parsers[agent](path, capture=cfg["capture"])
        except AgySessionUnreadable as exc:
            total_failed += 1
            if not args.quiet:
                print(f"skip {path.name}: {exc} (will retry)", file=sys.stderr)
            continue
        total_files += 1
        total_events += len(events)
        if args.dry_run:
            if not args.quiet:
                traces_n = sum(1 for e in events if e["type"] == "trace-create")
                print(f"[dry-run] {agent}: {path.name} -> {traces_n} traces, {len(events)} events")
            continue
        sent, failed = post_events(events, cfg)
        total_sent += sent
        total_failed += failed
        upload_failed += failed
        if failed == 0:
            mark_synced(path, state)
            if str(path) in state:
                synced[str(path)] = state[str(path)]
        else:
            # Stop hammering a failing endpoint; backoff will postpone retries.
            break

    if not args.dry_run:
        updates = dict(synced)
        deletes: set[str] = set()
        clear_backoff_matching: float | None = None
        if upload_failed > 0:
            updates["_backoff"] = next_backoff_entry(state)
        elif total_sent > 0 and prior_backoff_at is not None:
            clear_backoff_matching = prior_backoff_at
        if args.prune_days > 0:
            deletes.update(prune_synced_sessions(args.agent, state, args.prune_days, dry_run=False))
        has_missing = any(not k.startswith("_") and not pathlib.Path(k).exists() for k in state)
        if updates or deletes or has_missing or clear_backoff_matching is not None:
            try:
                save_state(
                    state_path,
                    updates,
                    deletes=deletes,
                    prune_missing=True,
                    clear_backoff_matching=clear_backoff_matching,
                )
            except Exception:
                pass
    elif args.prune_days > 0 and not args.quiet:
        would_prune = prune_synced_sessions(args.agent, state, args.prune_days, dry_run=True)
        if would_prune:
            print(f"[dry-run] would prune {len(would_prune)} synced {args.agent} session(s) older than {args.prune_days:g}d")

    if not args.quiet:
        print(
            f"Synced {total_files} file(s): {total_events} events "
            f"(sent={total_sent}, failed={total_failed}, host={cfg['host']})"
        )
    return 0 if total_failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
