"""Antigravity CLI (agy) sessions, read from its SQLite store of protobuf steps."""

from __future__ import annotations

import json
import pathlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..common import (
    _build_trace_scores,
    _iso_now,
    clip_text,
    det_uuid,
    estimate_cost_usd,
    format_payload,
    format_status_message,
    redact_clip,
)


def _infer_agy_provider(model: str) -> str:
    ml = (model or "").lower()
    if any(k in ml for k in ("claude", "opus", "sonnet", "haiku")):
        return "anthropic"
    if "gpt" in ml:
        return "openai"
    return "google"


def _summarize_tool_results(results: list[dict[str, Any]], capture: str = "sanitized") -> str:
    lines: list[str] = []
    for tr in results:
        status = "error" if tr.get("is_error") else "ok"
        raw_out = tr.get("output")
        out_str = (raw_out if isinstance(raw_out, str) else json.dumps(raw_out, ensure_ascii=False, default=str)).strip()
        if out_str:
            out_str = redact_clip(out_str, 300) if capture == "sanitized" else clip_text(out_str, 300)
        lines.append(f"tool:{tr.get('name', 'unknown')} ({status}): {out_str}" if out_str else f"tool:{tr.get('name', 'unknown')} ({status})")
    return "\n".join(lines)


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
        turn = {
            "key": key,
            "input": text,
            "start_ts": ts,
            "end_ts": ts,
            "gens": [],
            "tools": [],
            "pending_tool_results": [],
        }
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
                "tool_names": [],
                "prev_tool_results": list(current["pending_tool_results"]),
            })
            current["pending_tool_results"].clear()
        else:
            is_err = status == AGY_STATUS_ERROR
            output = (_pb_str(payload, 31, 2) or _pb_str(payload, 31, 3)) if is_err else _pb_str(payload, 140, 2, 1)
            args_raw = _pb_str(payload, 5, 4, 3)
            try:
                args: Any = json.loads(args_raw) if args_raw else None
            except json.JSONDecodeError:
                args = args_raw
            tool_name = _pb_str(payload, 5, 4, 2) or "unknown"
            tool_rec = {
                "idx": idx,
                "call_id": _pb_str(payload, 5, 4, 1) or f"step-{idx}",
                "name": tool_name,
                "input": args,
                "output": output,
                "is_error": is_err,
                "start_ts": start_ts,
                "end_ts": end_ts,
            }
            current["tools"].append(tool_rec)
            current["pending_tool_results"].append(tool_rec)
            if current["gens"]:
                current["gens"][-1]["tool_names"].append(tool_name)

    agent_tag = "agy"
    events: list[dict] = []
    for turn in turns:
        if not (turn["gens"] or turn["tools"]):
            continue
        key = f"{conv_id}:{turn['key']}"
        trace_id = det_uuid(f"agy:trace:{key}")
        last_model = next((g["model"] for g in reversed(turn["gens"]) if g["model"] != "unknown"), "unknown")
        provider = _infer_agy_provider(last_model)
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
                "endTime": turn["end_ts"],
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
            gen_provider = _infer_agy_provider(g["model"])
            out_text = g["text"].strip() if g["text"] else ""
            if g["tool_names"]:
                suffix = f"[tool_calls: {', '.join(g['tool_names'])}]"
                out_text = f"{out_text}\n{suffix}" if out_text else suffix
            if n == 1:
                gen_input = format_payload(turn["input"], capture)
            elif g["prev_tool_results"]:
                gen_input = format_payload(_summarize_tool_results(g["prev_tool_results"], capture), capture)
            else:
                gen_input = None
            gen_body: dict[str, Any] = {
                "id": det_uuid(f"agy:gen:{conv_id}:{g['idx']}"),
                "traceId": trace_id,
                "name": f"{agent_tag}:turn-{n}",
                "model": f"{gen_provider}/{g['model']}",
                "startTime": g["start_ts"],
                "endTime": g["end_ts"],
                "output": format_payload(out_text, capture) if out_text else None,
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
            }
            if gen_input is not None:
                gen_body["input"] = gen_input
            events.append({
                "id": det_uuid(f"ev:agy:gen:{conv_id}:{g['idx']}"),
                "type": "generation-create",
                "timestamp": g["end_ts"],
                "body": gen_body,
            })

        for t in turn["tools"]:
            span_body: dict[str, Any] = {
                "id": det_uuid(f"agy:tool:{conv_id}:{t['idx']}"),
                "traceId": trace_id,
                "name": f"tool:{t['name']}",
                "startTime": t["start_ts"],
                "endTime": t["end_ts"],
                "level": "ERROR" if t["is_error"] else "DEFAULT",
                "input": format_payload(t["input"], capture),
                "output": format_payload(t["output"], capture),
                "metadata": {"toolName": t["name"], "callId": t["call_id"], "isError": t["is_error"]},
            }
            if t["is_error"]:
                sm = format_status_message(t["output"], capture)
                if sm:
                    span_body["statusMessage"] = sm
            events.append({
                "id": det_uuid(f"ev:agy:tool:{conv_id}:{t['idx']}"),
                "type": "span-create",
                "timestamp": t["end_ts"],
                "body": span_body,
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
