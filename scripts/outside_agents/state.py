from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import agentfs
import host_local
import limits as qlimits

from .catalog import DEFAULT_ORDER, KINDS, pi_model, resolve_agent
from .common import _now

AUTH_DEMOTE = timedelta(days=7)


def _active(entry: dict | None, now: datetime) -> datetime | None:
    if not entry:
        return None
    try:
        until = datetime.fromisoformat(entry["until"])
    except (KeyError, TypeError, ValueError):
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=now.tzinfo)
    return until if until > now else None


def order_candidates(
    conf: list[str], records: dict, now: datetime, purpose: str, caller: str,
    blocked: dict[str, str] | None = None,
    quota: dict[str, tuple[int, int]] | None = None,
    families: dict[str, str] | None = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """`blocked`: agent -> ISO `until` of a usage limit on it or its quota group (limits.json)."""
    blocked = blocked or {}
    auth = records.get("auth", {})
    raw_last_used = records.get("last_used")
    last_used = raw_last_used if isinstance(raw_last_used, dict) else {}
    live: list[str] = []
    skipped: list[tuple[str, str]] = []
    for name in conf:
        until = blocked.get(name)
        if until:
            skipped.append((name, f"rate_limit until {datetime.fromisoformat(until).astimezone():%Y-%m-%d %H:%M}"))
        else:
            live.append(name)
    # Stable sorts in reverse precedence: LRU, transport, quota, auth, caller family.
    quota = quota or {}
    live.sort(key=lambda n: str(last_used.get(n) or ""))
    live.sort(key=lambda n: 0 if KINDS[n].group in ("kiro-cli", "kiro-acp") else 1)
    def quota_key(name: str) -> tuple[int, int]:
        band, bucket = quota.get(name, (0, 5))
        return band, bucket if band == 0 else 0

    live.sort(key=quota_key)
    live.sort(key=lambda n: _active(auth.get(n), now) is not None)
    if purpose in ("review", "investigate", "delegate") and caller != "unknown":
        live.sort(key=lambda n: (families or {}).get(n, KINDS[n].family) == caller)
    return live, skipped


class ConfError(Exception):
    pass


def runtime_dir() -> Path:
    override = os.environ.get("OUTSIDE_AGENT_DIR")
    if override:
        return Path(override)
    return agentfs.agent_dir()


def conf_path() -> Path:
    return runtime_dir() / "outside-agents.conf"


def state_path() -> Path:
    return runtime_dir() / "state" / "outside-agents.json"


def source() -> str:
    return "host-local.json" if "outsideAgents" in host_local.load() else "outside-agents.conf (legacy)"


def read_conf() -> list[str]:
    config = host_local.load()
    configured = config.get("outsideAgents")
    if "outsideAgents" in config:
        if not isinstance(configured, list):
            raise ConfError("outsideAgents in host-local.json must be a list of known agent names")
        names = []
        for item in configured:
            if not isinstance(item, str) or resolve_agent(item) not in KINDS:
                raise ConfError(f"unknown outside agent {item!r} in host-local.json outsideAgents")
            name = resolve_agent(item)
            if name not in names:
                names.append(name)
        return names
    return read_legacy_conf()


def filter_allowed(names: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    live, skipped = [], []
    for name in names:
        runner = KINDS[name].runner
        harness = ({"claude": "claude", "openai": "codex"}[KINDS[name].family]
                   if runner in ("direct", "kiro-gw", "kiro-acp") else runner)
        if not host_local.allowed_harness(harness):
            reason = f"harness {harness} disallowed"
        elif runner == "kiro-gw" and host_local.kiro_mode() != "local":
            reason = "kiroGateway.mode is not local"
        else:
            reason = None
        if reason:
            skipped.append((name, reason))
        else:
            live.append(name)
    return live, skipped


def read_legacy_conf() -> list[str]:
    p = conf_path()
    if not p.exists() and not os.environ.get("OUTSIDE_AGENT_DIR"):
        legacy = Path(os.path.expanduser("~/.agent-skills-setup/outside-agents.conf"))
        if legacy.exists():
            p = legacy
    if not p.exists():
        raise ConfError(f"no {p}; run: outside-agent.sh init")
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ConfError(f"cannot read {p}: {exc}") from exc
    names = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        resolved = resolve_agent(line)
        if resolved not in KINDS:
            raise ConfError(
                f"unknown outside agent '{line}' in {p}; known: {' '.join(DEFAULT_ORDER)}"
            )
        if resolved not in names:
            names.append(resolved)
    return names


def _read_state_unlocked() -> dict:
    try:
        d = json.loads(state_path().read_text())
    except (OSError, ValueError):
        d = None
    if not isinstance(d, dict):
        d = {}
    for key in ("auth", "last_used"):
        if not isinstance(d.get(key), dict):
            d[key] = {}
    return d


def load_state() -> dict:
    d = _read_state_unlocked()
    groups = d.pop("groups", None)
    if isinstance(groups, dict) and groups:
        _migrate_groups(groups)
        update_state(lambda s: s.pop("groups", None))
    return d


# Rate limits used to live here per transport group; they now live in limits.json per quota group.
_OLD_GROUPS = {"kiro": "kiro", "kiro-cli": "kiro", "kiro-acp": "kiro", "agy": "antigravity-gemini", "claude": "claude-sub", "codex": "chatgpt-sub"}


def _migrate_groups(groups: dict) -> None:
    now = _now()
    for g, v in groups.items():
        until = _active(v, now)
        if until:
            qlimits.record(qlimits.default_path(), f"group:{_OLD_GROUPS.get(g, g)}", until, "exhausted",
                           "migrated from outside-agents.json", "outside", str(v.get("by", "")), now=now, rng=lambda: 0.0)


def save_state(d: dict) -> None:
    agentfs.atomic_write_text(state_path(), json.dumps(d, indent=2))


def update_state(mutator: Callable[[dict], None]) -> dict:
    """Lock, re-read, mutate, and atomically persist outside-agents.json."""
    target = state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target.with_name(target.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fresh = _read_state_unlocked()
        mutator(fresh)
        save_state(fresh)
        return fresh


def record_auth(name: str, until: datetime) -> None:
    """Demote `name` after an auth failure under a lock so parallel runs do not clobber each other."""
    update_state(lambda fresh: fresh["auth"].__setitem__(name, {"until": until.isoformat()}))


def limit_source(name: str, model: str | None = None) -> str:
    if name == 'direct:pi':
        model = model or pi_model()[0]
        if model:
            return f'model:{model}'
    return f'agent:{name}'


def _blocked(conf: list[str], model: str | None = None) -> dict[str, str]:
    sources = {n: limit_source(n, model) for n in conf}
    hits = qlimits.check(list(sources.values()))
    return {n: hits[src]['until'] for n, src in sources.items() if src in hits}


UNPARSED_LIMIT = timedelta(minutes=15)


def _record_limit(name: str, out: str, model: str | None = None) -> dict:
    """Store a usage limit for `name`. One the shared parser cannot read blocks only this agent,
    briefly: a vague "limit reached" must not take a whole quota group (and Pi's models) out."""
    source = limit_source(name, model)
    res = qlimits.record_text(source, out, by=name)
    if res["limited"]:
        return res
    now = _now()
    entry = qlimits.record(qlimits.default_path(), source, now + UNPARSED_LIMIT, "burst", out, source, name, now=now)
    return {"limited": True, "key": source, **entry}


def _earliest_reset(conf: list[str], model: str | None = None) -> str | None:
    return min(_blocked(conf, model).values(), key=datetime.fromisoformat, default=None)
