"""Claude Code session transcripts (~/.claude/projects/**/<session>.jsonl, with subagent sidechains)."""

from __future__ import annotations

import pathlib
from typing import Optional

from ..common import (
    _build_trace_scores,
    _iso_now,
    _read_jsonl_rows,
    det_uuid,
    estimate_cost_usd,
    format_payload,
    format_status_message,
)
from .blocks import _extract_text_from_blocks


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
                span_body = {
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
                }
                if is_err:
                    sm = format_status_message(tr.get("output") if tr else None, capture)
                    if sm:
                        span_body["statusMessage"] = sm
                turn_events.append({
                    "id": det_uuid(f"ev:claude:tool:{session_id}:{tool_id}"),
                    "type": "span-create",
                    "timestamp": t_end,
                    "body": span_body,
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
                "endTime": end_ts,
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
                emit_cache_hit=not (provider_prefix in ("kiro-claude", "kiro-claude-acp") and total_cache_r == 0 and total_cache_w == 0),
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
                    sub_span_body = {
                        "id": det_uuid(f"claude:subtool:{session_id}:{agent_id}:{tool_id}"),
                        "traceId": parent_trace_id,
                        "parentObservationId": sub_span_id,
                        "name": f"tool:{tu['name']}",
                        "startTime": tu["start_ts"],
                        "endTime": t_end,
                        "level": "ERROR" if is_err else "DEFAULT",
                        "input": format_payload(tu.get("input"), capture),
                        "output": format_payload(tr.get("output") if tr else None, capture),
                    }
                    if is_err:
                        sm = format_status_message(tr.get("output") if tr else None, capture)
                        if sm:
                            sub_span_body["statusMessage"] = sm
                    sub_events.append({
                        "id": det_uuid(f"ev:claude:subtool:{session_id}:{agent_id}:{tool_id}"),
                        "type": "span-create",
                        "timestamp": t_end,
                        "body": sub_span_body,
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
