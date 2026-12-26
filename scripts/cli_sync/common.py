"""Shared constants, redaction, timestamp, JSONL, and scoring helpers for cli_sync."""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

_SCRIPTS_DIR = str(pathlib.Path(__file__).resolve().parent.parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from host_sync.catalog import estimate_cost_usd  # noqa: E402,F401

NAMESPACE = uuid.UUID("c1a0de00-7a9f-4e4e-9b2a-111122223333")
MAX_CHARS = 8000
BATCH_SIZE = 50
HTTP_TIMEOUT_S = 10
REDACT_MARGIN = 4096
UNSAFE_TAIL = 1024
MAX_DEPTH = 64

# Ported from extensions/lib/langfuse.ts. Name-based patterns anchor on identifier starts
# ((?<![\w.-])) to stay linear on long inputs; keep predicate avoids kebab-case false positives.
SECRET_WORD = (
    r"(?:api[_-]?key|apikey|secret|token|passw(?:or)?d|passphrase|credentials?|"
    r"authorization|private[_-]?key|access[_-]?key|signing[_-]?key|encryption[_-]?key|"
    r"cookie|session[_-]?id)(?-i:(?![a-z]))"
)
_SECRET_WORD_RE = re.compile(SECRET_WORD, re.IGNORECASE)
_SHORT_SECRET_SUFFIX_RE = re.compile(r"(?:^|[_.-])_?(?:pass|pwd|auths?)$", re.IGNORECASE)


def _is_secret_field(name: str) -> bool:
    return bool(_SECRET_WORD_RE.search(name) or _SHORT_SECRET_SUFFIX_RE.search(name))


class _SecretFieldMatcher:
    @staticmethod
    def search(name: str) -> bool:
        return _is_secret_field(name)

    @staticmethod
    def match(name: str) -> bool:
        return _is_secret_field(name)


SECRET_FIELD = _SecretFieldMatcher()
NOT_REDACTED = r"(?!(?:\w+\s+)?<REDACTED>(?:$|[\s\"',;)}&\]\\]))"
_SK_CONTIGUOUS_RE = re.compile(r"[A-Za-z0-9_]{16}")

SecretPattern = tuple[re.Pattern[str], Optional[Callable[[str], bool]]]

_keep_sk: Callable[[str], bool] = lambda m: not _SK_CONTIGUOUS_RE.search(m[3:])

SECRET_PATTERNS: tuple[SecretPattern, ...] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|$)"), None),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), None),
    (re.compile(r"\b(?:sk|pk)-lf-[A-Za-z0-9_-]{8,}"), None),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), _keep_sk),
    (re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"), None),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), None),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), None),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"), None),
    (re.compile(r"\bnpm_[A-Za-z0-9]{30,}"), None),
    (re.compile(r"\bxox[abeprs]-[A-Za-z0-9-]{10,}"), None),
    (re.compile(r"\bxapp-[A-Za-z0-9-]{10,}"), None),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), None),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), None),
    (re.compile(r"((?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s@/]+(?=@)", re.IGNORECASE), None),
    (re.compile(r"([?&](?:key|api[_-]?key|token|access[_-]?token|auth|sig|signature|secret|client[_-]?secret|password)=)[^&\s#\"']+", re.IGNORECASE), None),
    (re.compile(r"((?:Proxy-)?Authorization[\"']?\s*:\s*[\"']?(?:(?:Bearer|Basic|Token|Digest)\s+)?)[^\s\"']+", re.IGNORECASE), None),
    (re.compile(r"((?:Set-)?Cookie[\"']?\s*:\s*[\"']?)[^\r\n\"']+", re.IGNORECASE), None),
    (re.compile(r"(\bBearer\s+)(?=[A-Za-z0-9._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE), None),
    # [ \t] and bounded line gap keep non-matching long inputs O(n) in Python re.
    (re.compile(r"(\bmachine[ \t]+\S+[ \t][^\n]{0,256}?\bpassword[ \t]+)\S+", re.IGNORECASE), None),
    (re.compile(r"(\s(?:-u|--user)\s+[\"']?[^\s:\"'`]+:)[^\s\"']+"), None),
)

_XML_TAG_HEAD_RE = re.compile(r"<([\w.-]+)>", re.IGNORECASE)

# Two-stage scanning: match only key+separator first, then anchored-match the value iff the key is secret.
NAME_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (
        re.compile(r"name:[ \t]*[\"']?(?<![\w.-])([\w.-]+)[\"']?[ \t]*\r?\n[ \t]*(?:-[ \t]+)?value:[ \t]*", re.IGNORECASE),
        re.compile(rf"{NOT_REDACTED}\S[^\n]*", re.IGNORECASE),
    ),
    (
        re.compile(r"^[ \t]*(?:-[ \t]+)?[\"']?([\w.-]+)[\"']?[ \t]*:[ \t]*", re.IGNORECASE | re.MULTILINE),
        re.compile(rf"(?![|>\{{\[]){NOT_REDACTED}\S[^\n]*", re.IGNORECASE),
    ),
    (
        re.compile(r'(?<![\w.-])([\w.-]+)["\']?\s*[:=](?!=)\s*"', re.IGNORECASE),
        re.compile(rf'{NOT_REDACTED}(?:\\.|[^"\\\n])+(?=")', re.IGNORECASE),
    ),
    (
        re.compile(r"(?<![\w.-])([\w.-]+)[\"']?\s*[:=](?!=)\s*'", re.IGNORECASE),
        re.compile(rf"{NOT_REDACTED}(?:\\.|[^'\\\n])+(?=')", re.IGNORECASE),
    ),
    (
        re.compile(r"(?<![\w.-])([\w.-]+)[\"']?[ \t]*[:=](?!=)[ \t]*", re.IGNORECASE),
        re.compile(rf"{NOT_REDACTED}[^\s\"'`;&,)}}\]]+", re.IGNORECASE),
    ),
    # Indented next-line unquoted scalar (allows blank lines; unindented next lines stay untouched
    # so empty env vars like `API_KEY=\nNODE_ENV=production` do not swallow the following assignment).
    (
        re.compile(r"(?<![\w.-])([\w.-]+)[\"']?[ \t]*[:=](?!=)(?:[ \t]*\r?\n)+[ \t]+", re.IGNORECASE),
        re.compile(
            rf"(?![\"']?[\w.-]+[\"']?[ \t]*(?::(?=\s|$)|=(?![=\s\"',;)}}\]]|$))){NOT_REDACTED}[^\s\"'`;&,)}}\]]+",
            re.IGNORECASE,
        ),
    ),
    (
        re.compile(r'(?<!\\)\\+"([\w.-]+)\\+"\s*:\s*\\+"', re.IGNORECASE),
        re.compile(rf'{NOT_REDACTED}[^"\\]+', re.IGNORECASE),
    ),
)

_TMP_ROOTS = (
    "/tmp",
    "/private/tmp",
    "/var/tmp",
    "/private/var/tmp",
    "/var/folders",
    "/private/var/folders",
)


def det_uuid(key: str) -> str:
    return str(uuid.uuid5(NAMESPACE, key))


def _redact_xml_tags(text: str) -> str:
    parts: list[str] = []
    last = 0
    pos = 0
    while True:
        m = _XML_TAG_HEAD_RE.search(text, pos)
        if m is None:
            break
        prefix_end = m.end()
        name = m.group(1)
        if _is_secret_field(name):
            close_start = text.find("<", prefix_end)
            closing = f"</{name}>"
            if close_start > prefix_end and text[close_start : close_start + len(closing)].lower() == closing.lower():
                parts.append(text[last:prefix_end])
                parts.append("<REDACTED>")
                last = close_start
                pos = close_start + len(closing)
                continue
        pos = prefix_end
    if not parts:
        return text
    parts.append(text[last:])
    return "".join(parts)


def _redact_name_values(text: str, head: re.Pattern[str], value: re.Pattern[str]) -> str:
    parts: list[str] = []
    last = 0
    pos = 0
    while True:
        m = head.search(text, pos)
        if m is None:
            break
        prefix_end = m.end()
        if _is_secret_field(m.group(1)):
            vm = value.match(text, prefix_end)
            if vm is not None:
                parts.append(text[last:prefix_end])
                parts.append("<REDACTED>")
                last = vm.end()
                pos = vm.end()
                continue
        pos = prefix_end
    if not parts:
        return text
    parts.append(text[last:])
    return "".join(parts)


def redact_text(text: str) -> str:
    out = text
    for pat, keep in SECRET_PATTERNS:
        has_group = bool(pat.groups)

        def _replace(
            m: re.Match[str],
            _keep: Optional[Callable[[str], bool]] = keep,
            _has_group: bool = has_group,
        ) -> str:
            matched = m.group(0)
            if _keep is not None and _keep(matched):
                return matched
            return f"{m.group(1)}<REDACTED>" if _has_group else "<REDACTED>"

        out = pat.sub(_replace, out)
    out = _redact_xml_tags(out)
    for head, value in NAME_VALUE_PATTERNS:
        out = _redact_name_values(out, head, value)
    return out


def redact_window(text: str, limit: int) -> str:
    if len(text) <= limit:
        return redact_text(text)
    redacted = redact_text(text[:limit])
    return redacted[: max(0, len(redacted) - UNSAFE_TAIL)]


def clip_text(text: str, max_chars: int = MAX_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n...[truncated {len(text) - max_chars} chars]"


def redact_clip(text: str, max_chars: int = MAX_CHARS) -> str:
    redacted = redact_window(text, max_chars + REDACT_MARGIN)
    if len(text) <= max_chars and len(redacted) <= max_chars:
        return redacted
    return f"{redacted[:max_chars]}\n...[truncated {max(0, len(text) - max_chars)} chars]"


def redact_value(value: Any, max_chars: int = MAX_CHARS) -> Any:
    budget = max_chars + REDACT_MARGIN
    stack: set[int] = set()

    def _walk(v: Any, depth: int, secret: bool) -> Any:
        nonlocal budget
        if isinstance(v, str):
            limit = max(0, budget)
            budget -= len(v) + 2
            if secret:
                return "<REDACTED>"
            out = redact_window(v, limit)
            return f"{out}\n...[truncated {len(v) - len(out)} chars]" if len(v) > limit else out
        if v is None or isinstance(v, (bool, int, float)):
            budget -= 6
            return "<REDACTED>" if secret and v is not None else v
        if isinstance(v, bytes):
            return _walk(v.decode("utf-8", errors="replace"), depth, secret)
        oid = id(v)
        if oid in stack:
            return "[circular]"
        if depth >= MAX_DEPTH:
            return "[too deep]"
        if isinstance(v, (list, tuple)):
            stack.add(oid)
            try:
                out_list: list[Any] = []
                for item in v:
                    if budget <= 0:
                        out_list.append("[clipped]")
                        break
                    out_list.append(_walk(item, depth + 1, secret))
                return out_list
            finally:
                stack.discard(oid)
        if isinstance(v, dict):
            stack.add(oid)
            try:
                out_dict: dict[str, Any] = {}
                for k, item in v.items():
                    if budget <= 0:
                        out_dict["[clipped]"] = True
                        break
                    ks = str(k)
                    budget -= len(ks) + 4
                    out_dict[redact_text(ks)] = _walk(item, depth + 1, secret or bool(SECRET_FIELD.match(ks)))
                return out_dict
            finally:
                stack.discard(oid)
        return _walk(str(v), depth + 1, secret)

    return _walk(value, 0, False)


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

    if capture == "full":
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        return clip_text(text)
    if isinstance(value, str):
        return redact_clip(value)
    try:
        redacted = redact_value(value)
        return clip_text(json.dumps(redacted, ensure_ascii=False, default=str))
    except Exception:
        return "[unserializable]"


def format_status_message(value: Any, capture: str, max_chars: int = 500) -> Optional[str]:
    if value is None or capture == "metadata":
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if capture == "sanitized":
            return redact_clip(text, max_chars)
        return clip_text(text, max_chars)
    try:
        payload = redact_value(value, max_chars) if capture == "sanitized" else value
        text = json.dumps(payload, ensure_ascii=False, default=str).strip()
    except Exception:
        return "[unserializable]"
    if not text:
        return None
    return clip_text(text, max_chars)


def _is_path_under(path: pathlib.Path, root: pathlib.Path) -> bool:
    return path == root or path.is_relative_to(root)


def is_excluded_cwd(cwd: str | None, *, include_tmp: bool = False) -> bool:
    if not cwd or not str(cwd).strip():
        return False
    raw_str = os.path.expanduser(str(cwd).strip())
    if not os.path.isabs(raw_str):
        return False
    raw_path = pathlib.Path(os.path.normpath(raw_str))
    try:
        resolved_path = raw_path.resolve()
    except (OSError, ValueError):
        resolved_path = raw_path

    candidates = [raw_path, resolved_path]

    excluded_projects = {
        p.strip() for p in os.getenv("LANGFUSE_EXCLUDE_PROJECTS", "").split(",") if p.strip()
    }
    if excluded_projects and (raw_path.name in excluded_projects or resolved_path.name in excluded_projects):
        return True

    roots: list[str] = [
        p.strip() for p in os.getenv("LANGFUSE_EXCLUDE_CWDS", "").split(",") if p.strip()
    ]
    if not include_tmp and os.getenv("LANGFUSE_INCLUDE_TMP") != "1":
        roots.extend(_TMP_ROOTS)
        roots.append(tempfile.gettempdir())

    for root_str in roots:
        expanded_root = os.path.expanduser(root_str)
        if not os.path.isabs(expanded_root):
            continue
        root_raw = pathlib.Path(os.path.normpath(expanded_root))
        try:
            root_resolved = root_raw.resolve()
        except (OSError, ValueError):
            root_resolved = root_raw
        for cand in candidates:
            if _is_path_under(cand, root_raw) or _is_path_under(cand, root_resolved):
                return True
    return False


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
    emit_cache_hit: bool = True,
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
    if emit_cache_hit and prompt_tokens > 0:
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


