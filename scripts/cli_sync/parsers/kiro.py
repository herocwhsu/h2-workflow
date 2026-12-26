"""Native kiro-cli sessions (~/.kiro/sessions/<hash>/sess_<id>/messages.jsonl)."""

from __future__ import annotations

import json
import pathlib
from datetime import timedelta
from typing import Any

from outside_agents.catalog import model_family

from ..common import (
    _build_trace_scores,
    _iso_from_dt,
    _iso_now,
    _parse_iso,
    det_uuid,
    format_payload,
    format_status_message,
)


def parse_kiro_session(path: pathlib.Path, capture: str = "sanitized") -> list[dict]:
    """Parse a native kiro-cli session (~/.kiro/sessions/<hash>/sess_<id>/messages.jsonl)."""
    meta_file = path.with_name("session.json")
    session_meta: dict[str, Any] = {}
    if meta_file.is_file():
        try:
            loaded = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        session_meta = loaded if isinstance(loaded, dict) else {}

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
        except ValueError:
            continue
        if not isinstance(rec, dict):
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
            raw_elapsed = payload.get("elapsedTime")
            if raw_elapsed is not None:
                try:
                    parsed_elapsed = int(float(raw_elapsed))
                    if parsed_elapsed >= 0:
                        cur["elapsed_ms"] = parsed_elapsed
                except (TypeError, ValueError, OverflowError):
                    pass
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
        family = {"claude": "claude", "openai": "gpt"}.get(model_family(model), "other")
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
        end_ts = t["end_ts"]
        if t["elapsed_ms"] > 0:
            start_dt = _parse_iso(t["start_ts"])
            if start_dt is not None:
                try:
                    end_ts = _iso_from_dt(start_dt + timedelta(milliseconds=float(t["elapsed_ms"])))
                except (TypeError, ValueError, OverflowError):
                    pass
        status_str = str(t["status"] or "")
        is_err = status_str.strip().lower() not in ("", "success", "ok", "completed")
        events.append({
            "id": det_uuid(f"ev:kiro:trace:{key}"),
            "type": "trace-create",
            "timestamp": t["start_ts"],
            "body": {
                "id": trace_id,
                "timestamp": t["start_ts"],
                "endTime": end_ts,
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
        gen_body: dict[str, Any] = {
            "id": det_uuid(f"kiro:gen:{key}"),
            "traceId": trace_id,
            "name": f"{agent_tag}:turn-{t['idx']}",
            "model": f"kiro-cli/{model}",
            "startTime": t["start_ts"],
            "endTime": end_ts,
            "input": format_payload(t["input"], capture),
            "output": format_payload(out_text, capture) if out_text else None,
            "metadata": {
                "credits": round(t["credits"], 6),
                "elapsed_ms": t["elapsed_ms"],
                "status": t["status"],
            },
        }
        if is_err:
            gen_body["level"] = "ERROR"
            status_msg = format_status_message(f"kiro status: {status_str}", capture)
            if status_msg:
                gen_body["statusMessage"] = status_msg
        events.append({
            "id": det_uuid(f"ev:kiro:gen:{key}"),
            "type": "generation-create",
            "timestamp": end_ts,
            "body": gen_body,
        })
        events.extend(
            _build_trace_scores(
                "kiro",
                key,
                trace_id,
                end_ts,
                turns=max(1, len(t["outputs"])),
                tool_total=0,
                total_in=0,
                total_cache_r=0,
                total_cache_w=0,
            )
        )

    return events
