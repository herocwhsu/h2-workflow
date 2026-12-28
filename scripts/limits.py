#!/usr/bin/env python3
"""Usage/rate limits shared by Pi subagents and outside agents.

A limit hit is parsed for when the quota comes back (n) and stored in
~/.pi/agent/state/limits.json as `until = n + uniform(0, 10 min)`, so callers that
were blocked do not all return at the same second. Keys:
  group:<quota group>  an exhausted quota shared by every model/CLI on that plan
  model:<provider/id>  a short burst on one Pi model
  agent:<outside agent> a short burst on one outside agent

Usage:
  limits.py record --source model:<provider/id>|agent:<name> [--auth oauth|api_key] [--by X] < error-text
  limits.py check <source>...        JSON of blocked sources and model quota ranks
  limits.py status                    active limits, one per line
"""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import json
import os
import random
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agentfs  # noqa: E402

JITTER_S = 600
BURST_MIN = timedelta(minutes=2)
BURST_MAX = timedelta(minutes=5)
MAX_AHEAD = timedelta(days=35)
REASON_MAX = 200

def _status(code: str) -> str:
    # A status code after a status word or JSON key: not inside a path like foo.ts:429:3,
    # and not a count like "429 tokens".
    return (
        r"(?:^|[\s(\"'=\[{])" + code + r"(?=[\s{,)\]}\".]|$)"
        r"(?!\s*(?:tokens?|ms|bytes?|chars?|characters|lines?|items?|words?)\b)"
    )


LIMIT_RE = re.compile(
    r"rate[_ -]?limit(?!\.[a-z])|too many requests|resource_?exhausted|quota (?:exceeded|reached|will reset)"
    r"|usage limit|\b(?:request|rate|account|plan|quota) limit reached"
    r"|\b(?:5-hour|weekly|monthly|daily|session|opus|sonnet) limit|monthly_request_count"
    r"|individual quota|servicequotaexceeded|server requested \d+s retry delay"
    r"|exceeded your current quota|insufficient_quota|usage quota|reached your .{0,20}quota"
    r"|" + _status("429"),
    re.I,
)
OVERLOADED_RE = re.compile(_status("529") + r"|overloaded", re.I)
BURST_WORDS = re.compile(r"per ?minute|\brpm\b|\btpm\b|requests per min", re.I)
EXHAUSTED_WORDS = re.compile(
    r"usage limit|individual quota|monthly|weekly|daily|5-hour|per ?day|servicequotaexceeded"
    r"|credits?\b|session limit|opus limit|sonnet limit|quota (?:exceeded|reached)\b(?!.*per ?minute)"
    r"|exceeded your current quota|insufficient_quota|usage quota|reached your .{0,20}quota",
    re.I,
)
MONTHLY_RE = re.compile(r"monthly", re.I)
PER_DAY_RE = re.compile(r"per ?day", re.I)

_UNIT = r"(days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|ms|m|seconds?|secs?|sec|s)(?![a-z])"
_TOKEN = re.compile(r"(\d+(?:\.\d+)?)\s*" + _UNIT, re.I)
REL_RE = re.compile(
    r"(?:retryDelay[\"']?\s*[:=]\s*[\"']?|resets?\s+(?:in|after)\s+|try again in\s+~?|server requested\s+)"
    r"((?:\d+(?:\.\d+)?\s*" + _UNIT + r"\s*,?\s*(?:and\s+)?)+)",
    re.I,
)
# Only next to a reset word: a log line's own timestamp must not count as the reset time.
EPOCH_RE = re.compile(r"limit reached\|(\d{10}|\d{13})\b|resets?_at[\"']?\s*[:=]\s*[\"']?(\d{10}|\d{13})\b", re.I)
ISO_RE = re.compile(
    r"(?:resets?(?:_at)?|until|retry|available|after)\W{0,25}"
    r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)",
    re.I,
)
ABS_RE = re.compile(
    r"(?:resets?(?:\s+at)?|try again at)\s+"
    r"(?:(?P<dow>mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+"
    r"|(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+"
    r"(?:(?P<yr>\d{4})\s+)?(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ampm>am|pm)?"
    r"(?:\s*\((?P<tz>[A-Za-z_/+0-9-]{1,40})\)|\s*(?P<tz2>UTC|GMT|Z|[PMCE][SD]?T)\b)?",
    re.I,
)
_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
_TZ_ALIASES = {
    "utc": "UTC", "gmt": "UTC", "z": "UTC",
    "pt": "America/Los_Angeles", "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles",
    "mt": "America/Denver", "mst": "America/Denver", "mdt": "America/Denver",
    "ct": "America/Chicago", "cst": "America/Chicago", "cdt": "America/Chicago",
    "et": "America/New_York", "est": "America/New_York", "edt": "America/New_York",
}


def _add(t: datetime, d: timedelta) -> datetime:
    """Elapsed time, not wall-clock: correct across DST changes."""
    return (t.astimezone(timezone.utc) + d).astimezone(t.tzinfo)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
]


@dataclass
class Limit:
    kind: str  # "burst" | "exhausted"
    n: datetime | None
    delay: timedelta | None = None


def redact(text: str) -> str:
    for pat in SECRET_PATTERNS:
        text = pat.sub("[redacted]", text)
    return text


def is_overloaded(text: str) -> bool:
    return bool(OVERLOADED_RE.search(text))


def _duration(text: str) -> timedelta:
    total = 0.0
    limit = MAX_AHEAD.total_seconds() * 2
    for num, unit in _TOKEN.findall(text):
        u = unit.lower()
        if u == "ms":
            total += float(num) / 1000
        elif u.startswith("mi") or u == "m":
            total += float(num) * 60
        else:
            total += float(num) * _SECONDS[u[0]]
        if total > limit:
            return timedelta(seconds=limit)
    return timedelta(seconds=total)


def _zone(name: str | None, now: datetime):
    if name:
        name = _TZ_ALIASES.get(name.lower(), name)
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return now.tzinfo


def _absolute(m: re.Match, now: datetime) -> datetime | None:
    if not m.group("ampm") and not m.group("min"):
        return None  # a bare number is not a time
    hour = int(m.group("h"))
    minute = int(m.group("min") or 0)
    ampm = (m.group("ampm") or "").lower()
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    tz = _zone(m.group("tz") or m.group("tz2"), now)
    local_now = now.astimezone(tz)
    if m.group("mon"):
        year = int(m.group("yr")) if m.group("yr") else local_now.year
        try:
            t = datetime(year, _MONTHS.index(m.group("mon")[:3].lower()) + 1, int(m.group("day")), hour, minute, tzinfo=tz)
        except ValueError:
            return None
        if not m.group("yr") and t <= now:
            try:
                t = t.replace(year=year + 1)
            except ValueError:
                return None
        return t
    t = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if m.group("dow"):
        ahead = (_DAYS.index(m.group("dow")[:3].lower()) - t.weekday()) % 7
        t += timedelta(days=ahead)
        if t <= now:
            t += timedelta(days=7)
        return t
    return t if t > now else t + timedelta(days=1)


def _reset_candidates(text: str, now: datetime):
    for m in EPOCH_RE.finditer(text):
        raw = int(m.group(1) or m.group(2))
        try:
            yield datetime.fromtimestamp(raw / 1000 if raw > 10**11 else raw, tz=timezone.utc), None
        except (OverflowError, OSError, ValueError):
            continue
    for m in ISO_RE.finditer(text):
        try:
            t = datetime.fromisoformat(m.group(1).replace("Z", "+00:00").replace(" ", "T"))
        except ValueError:
            continue
        yield (t if t.tzinfo else t.replace(tzinfo=now.tzinfo)), None
    for m in REL_RE.finditer(text):
        d = _duration(m.group(1))
        if d.total_seconds() > 0:
            yield _add(now, d), d
    for m in ABS_RE.finditer(text):
        t = _absolute(m, now)
        if t:
            yield t, None


def _reset_time(text: str, now: datetime) -> tuple[datetime | None, timedelta | None]:
    """The first reset time in range: (now, now + 35 days]."""
    for t, d in _reset_candidates(text, now):
        if now < t <= now + MAX_AHEAD:
            return t, d
    return None, None


def _first_of_next_month_utc(now: datetime) -> datetime:
    u = now.astimezone(timezone.utc)
    y, mo = (u.year + 1, 1) if u.month == 12 else (u.year, u.month + 1)
    return datetime(y, mo, 1, tzinfo=timezone.utc)


def _next_midnight(now: datetime, zone: str) -> datetime:
    tz = ZoneInfo(zone)
    local = now.astimezone(tz)
    return (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def parse_limit(text: str, now: datetime) -> Limit | None:
    """None when `text` is not a usage/rate limit (529 overloaded is not one: retry elsewhere)."""
    if not text or not LIMIT_RE.search(text):
        return None
    n, delay = _reset_time(text, now)
    if BURST_WORDS.search(text):
        kind = "burst"
    elif EXHAUSTED_WORDS.search(text):
        kind = "exhausted"
    elif n is not None:
        kind = "burst" if n - now <= BURST_MAX else "exhausted"
    else:
        kind = "burst"
    if kind == "burst":
        wait = max(n - now if n else timedelta(0), BURST_MIN)
        return Limit("burst", _add(now, wait), delay)
    if n is None and MONTHLY_RE.search(text):
        n = _first_of_next_month_utc(now)
    elif n is None and PER_DAY_RE.search(text):
        n = _next_midnight(now, "America/Los_Angeles")
    return Limit("exhausted", n, delay)


def quota_group(source: str, catalog: dict, auth: str | None = None) -> str:
    groups = catalog.get("quotaGroups") or {}
    kind, _, name = source.partition(":")
    if kind == "model":
        # Model-level entries first ("antigravity/claude-*"): one provider can bill model
        # families against separate quotas.
        for g, spec in groups.items():
            if any("/" in p and fnmatch.fnmatchcase(name, p) for p in spec.get("providers") or []):
                return g
        provider = name.split("/", 1)[0]
        for wanted in ([f"{provider}:{auth}"] if auth else []) + [provider]:
            for g, spec in groups.items():
                if wanted in (spec.get("providers") or []):
                    return g
        return provider
    for g, spec in groups.items():
        if name in (spec.get("outside") or []):
            return g
    return name.split(":", 1)[0]


def group_default(group: str, catalog: dict, now: datetime) -> datetime:
    spec = (catalog.get("quotaGroups") or {}).get(group) or {}
    default = str(spec.get("default") or "1h")
    if default == "next-month":
        return _first_of_next_month_utc(now)
    d = _duration(default)
    return _add(now, d if d.total_seconds() > 0 else timedelta(hours=1))


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("limits"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"schemaVersion": 1, "limits": {}}


def _active(entry: dict, now: datetime) -> bool:
    try:
        return datetime.fromisoformat(entry["until"]) > now
    except (KeyError, TypeError, ValueError):
        return False


def record(path: Path, key: str, n: datetime, kind: str, reason: str, source: str, by: str,
           now: datetime | None = None, rng=random.random) -> dict:
    """Store a limit under an exclusive lock, merging with what other processes wrote."""
    now = now or datetime.now(timezone.utc)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{path}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _load(path)
        current = {k: v for k, v in data["limits"].items() if _active(v, now)}
        existing = current.get(key)
        if existing:
            # Still inside the current block: a repeat hit must not re-jitter or shorten it.
            try:
                if datetime.fromisoformat(existing["until"]) >= n:
                    return existing
            except (KeyError, TypeError, ValueError):
                pass
        until = _add(n, timedelta(seconds=rng() * JITTER_S))
        entry = {
            "n": n.isoformat(),
            "until": until.isoformat(),
            "kind": kind,
            "reason": redact(reason).strip()[:REASON_MAX],
            "source": source,
            "by": by,
            "at": now.isoformat(),
        }
        current[key] = entry
        _write(path, current)
        return entry


def _write(path: Path, limits: dict) -> None:
    agentfs.atomic_write_text(path, json.dumps({"schemaVersion": 1, "limits": limits}, indent=2) + "\n")


def clear(path: Path, keys: list[str] | None = None) -> None:
    """Remove `keys` (all limits when None) under the lock."""
    if not path.exists():
        return
    with open(f"{path}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _load(path)
        remaining = {} if keys is None else {k: v for k, v in data["limits"].items() if k not in keys}
        _write(path, remaining)


def blocking(path: Path, keys: list[str], now: datetime) -> dict | None:
    """The active limit among `keys` that lasts longest (a short burst must not hide a group block)."""
    limits = _load(path)["limits"]
    hits = [{**limits[k], "key": k} for k in keys if k in limits and _active(limits[k], now)]
    return max(hits, key=lambda e: datetime.fromisoformat(e["until"]), default=None)


def default_path() -> Path:
    return Path(os.environ.get("H2_LIMITS_FILE") or agentfs.agent_dir() / "state" / "limits.json")


def load_catalog_checked() -> tuple[dict, str | None]:
    path = Path(os.environ.get("H2_LIMITS_CATALOG") or Path(__file__).resolve().parent.parent / "catalog.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}, f"catalog {path.name}: expected JSON object"
        return data, None
    except (OSError, ValueError) as exc:
        return {}, f"catalog {path.name}: {exc}"


def load_catalog() -> dict:
    data, _ = load_catalog_checked()
    return data


def auth_type(provider: str) -> str | None:
    """`oauth` (a subscription shared with its CLI) or `api_key`, from Pi's auth.json."""
    try:
        entry = json.loads((agentfs.agent_dir() / "auth.json").read_text(encoding="utf-8")).get(provider)
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(entry, dict):
        return None
    return "oauth" if entry.get("type") == "oauth" else "api_key"


def keys_for(source: str, catalog: dict, auth: str | None) -> list[str]:
    return [source, f"group:{quota_group(source, catalog, auth)}"]


def _source_auth(source: str, given: str | None) -> str | None:
    if given or not source.startswith("model:"):
        return given
    return auth_type(source[len("model:"):].split("/", 1)[0])


def record_text(source: str, text: str, by: str, auth: str | None = None,
                now: datetime | None = None, path: Path | None = None, catalog: dict | None = None) -> dict:
    """Parse `text` and store a limit for `source`. `{"limited": False}` when it is not one."""
    now = now or datetime.now().astimezone()
    catalog = catalog if catalog is not None else load_catalog()
    limit = parse_limit(text, now)
    if not limit:
        return {"limited": False}
    auth = _source_auth(source, auth)
    if limit.kind == "exhausted":
        group = quota_group(source, catalog, auth)
        key = f"group:{group}"
        n = limit.n or group_default(group, catalog, now)
    else:
        key, n = source, limit.n
    entry = record(path or default_path(), key, n, limit.kind, text, source, by, now=now)
    return {"limited": True, "key": key, "kind": entry["kind"], "n": entry["n"], "until": entry["until"]}


def check(sources: list[str], now: datetime | None = None, path: Path | None = None,
          catalog: dict | None = None) -> dict:
    now = now or datetime.now().astimezone()
    catalog = catalog if catalog is not None else load_catalog()
    out = {}
    for source in sources:
        hit = blocking(path or default_path(), keys_for(source, catalog, _source_auth(source, None)), now)
        if hit:
            out[source] = {"key": hit["key"], "until": hit["until"], "kind": hit.get("kind")}
    return out


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Shared usage/rate limits for subagents and outside agents")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--source", required=True)
    r.add_argument("--auth", choices=("oauth", "api_key"))
    r.add_argument("--by", default="")
    c = sub.add_parser("check")
    c.add_argument("sources", nargs="*")
    sub.add_parser("status")
    a = p.parse_args(argv)
    if a.cmd == "record":
        print(json.dumps(record_text(a.source, sys.stdin.read(), a.by or a.source, a.auth)))
    elif a.cmd == "check":
        catalog, catalog_err = load_catalog_checked()
        result = check(a.sources, catalog=catalog)
        errors: list[str] = []
        if catalog_err:
            errors.append(catalog_err)
        try:
            import quota
            groups = quota.cached_groups()
            for source in a.sources:
                if source.startswith("model:"):
                    group = quota_group(source, catalog, _source_auth(source, None))
                    entry = groups.get(group)
                    if not isinstance(entry, dict) or type(entry.get('band')) is not int or entry['band'] not in (0, 1, 2) or type(entry.get('bucket')) is not int or not 0 <= entry['bucket'] <= 9:
                        entry = {'band': 0, 'bucket': 5}
                    result.setdefault(source, {}).update(group=group, band=entry['band'], bucket=entry['bucket'])
        except Exception as exc:
            errors.append(f"quota: {exc}")
        if errors:
            result["_errors"] = errors
        print(json.dumps(result))
    else:
        now = datetime.now().astimezone()
        for key, e in sorted(_load(default_path())["limits"].items()):
            if _active(e, now):
                until = datetime.fromisoformat(e["until"]).astimezone()
                print(f"{key}: {e.get('kind')} until {until:%Y-%m-%d %H:%M} ({e.get('by')})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
