"""Codex CLI session transcripts (~/.codex/sessions/**/rollout-*.jsonl)."""

from __future__ import annotations

import json
import pathlib
import re
from datetime import timedelta
from typing import Any

from ..common import (
    _build_trace_scores,
    _iso_from_dt,
    _iso_now,
    _parse_iso,
    _read_jsonl_rows,
    det_uuid,
    estimate_cost_usd,
    format_payload,
    format_status_message,
)
from .blocks import _extract_text_from_blocks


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
    except ValueError:
        return False
    if isinstance(parsed, dict):
        meta = parsed.get("metadata") or {}
        if isinstance(meta, dict) and meta.get("exit_code") not in (None, 0):
            return True
    return False


def _rate_limit_summary(payload: dict) -> dict:
    limits = payload.get("rate_limits")
    summary = {}
    if isinstance(limits, dict):
        for name in ("primary", "secondary"):
            window = limits.get(name)
            if isinstance(window, dict):
                fields = {key: window[key] for key in ("used_percent", "window_minutes", "resets_at", "resets_in_seconds") if key in window}
                if fields:
                    summary[name] = fields
    return summary


def latest_rate_limits(lines_or_path: Any) -> dict | None:
    return latest_rate_limits_with_timestamp(lines_or_path)[0]


def latest_rate_limits_with_timestamp(lines_or_path: Any) -> tuple[dict | None, str | None]:
    rows = _read_jsonl_rows(pathlib.Path(lines_or_path)) if isinstance(lines_or_path, (str, pathlib.Path)) else lines_or_path
    latest = None
    timestamp = None
    for row in rows:
        if isinstance(row, str):
            try:
                row = json.loads(row)
            except ValueError:
                continue
        if not isinstance(row, dict) or row.get("type") != "event_msg":
            continue
        payload = row.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        summary = _rate_limit_summary(payload)
        if summary:
            latest = summary
            timestamp = row.get("timestamp")
    return latest, timestamp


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
    rate_limits_by_turn: dict[str, dict] = {}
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
            elif et == "token_count":
                summary = _rate_limit_summary(payload)
                if summary:
                    rate_limits_by_turn[str(payload.get("turn_id") or active_turn_id)] = summary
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
            estimate_cost_usd(
                u["model"], max(0, u["input"] - u["cache_read"]), u["output"], u["cache_read"], u["cache_write"]
            )
            for u in t["usage_records"]
        )

        tool_total = len(t["tool_order"])
        tool_ok = 0
        sub_events: list[dict] = []

        for idx, u in enumerate(t["usage_records"], 1):
            uncached_in = max(0, u["input"] - u["cache_read"])
            cost = estimate_cost_usd(u["model"], uncached_in, u["output"], u["cache_read"], u["cache_write"])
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
                    "input": uncached_in,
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
            span_body: dict[str, Any] = {
                "id": det_uuid(f"codex:tool:{session_id}:{call_id}"),
                "traceId": trace_id,
                "name": f"tool:{tc['name']}",
                "startTime": tc["start_ts"],
                "endTime": t_end,
                "level": "ERROR" if is_err else "DEFAULT",
                "input": format_payload(tc.get("input"), capture),
                "output": format_payload(out_val, capture),
                "metadata": {"toolName": tc["name"], "callId": call_id, "isError": is_err},
            }
            if is_err:
                sm = format_status_message(out_val, capture)
                if sm:
                    span_body["statusMessage"] = sm
            sub_events.append({
                "id": det_uuid(f"ev:codex:tool:{session_id}:{call_id}"),
                "type": "span-create",
                "timestamp": t_end,
                "body": span_body,
            })

        rate_limits = rate_limits_by_turn.get(tid)
        tags = ["cli-sync", "harness:codex", f"agent:{agent_tag}", f"project:{project}", f"provider:{model_provider}"]
        events.append({
            "id": det_uuid(f"ev:codex:trace:{session_id}:{tid}"),
            "type": "trace-create",
            "timestamp": t["start_ts"],
            "body": {
                "id": trace_id,
                "timestamp": t["start_ts"],
                "endTime": t["end_ts"],
                "name": f"{agent_tag}:{project}",
                "sessionId": session_id,
                "tags": tags,
                "input": format_payload(t["user_text"], capture),
                "output": format_payload(t["assistant_text"], capture),
                "metadata": {
                    "source": "cli-sync",
                    **({"codex_rate_limits": rate_limits} if rate_limits else {}),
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
                emit_cache_hit=not (model_provider == "kiro" and total_cr == 0 and total_cw == 0),
            )
        )

    return events


# agy stores steps as protobuf blobs with no published schema. Field numbers below
# were mapped from agy 1.5.x conversation files; anything that fails to decode is skipped.
