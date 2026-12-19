"""Shared constants, redaction, timestamp, JSONL, and scoring helpers for cli_sync."""

from __future__ import annotations

import json
import pathlib
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

_SCRIPTS_DIR = str(pathlib.Path(__file__).resolve().parent.parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from host_sync.catalog import estimate_cost_usd  # noqa: E402,F401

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
        except (TypeError, ValueError):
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


