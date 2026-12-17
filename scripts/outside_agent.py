#!/usr/bin/env python3
"""Pick a working outside CLI agent per call. See docs/superpowers/specs/2026-10-05-outside-agent-design.md."""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

# macOS system Python 3.9 compatibility (datetime.UTC was added in 3.11)
UTC = getattr(_dt, "UTC", _dt.timezone.utc)  # noqa: UP017


class Kind(NamedTuple):
    name: str
    group: str
    family: str
    runner: str


KINDS: dict[str, Kind] = {
    k.name: k
    for k in (
        Kind("kiro-cli:claude", "kiro-cli", "claude", "kiro-cli"),
        Kind("kiro-cli:gpt", "kiro-cli", "openai", "kiro-cli"),
        Kind("kiro-gw:claude", "kiro", "claude", "kiro-gw"),
        Kind("kiro-gw:gpt", "kiro", "openai", "kiro-gw"),
        Kind("kiro-acp:claude", "kiro-acp", "claude", "kiro-acp"),
        Kind("kiro-acp:gpt", "kiro-acp", "openai", "kiro-acp"),
        Kind("agy:gemini", "agy", "gemini", "agy"),
        Kind("direct:claude", "claude", "claude", "direct"),
        Kind("direct:gpt", "codex", "openai", "direct"),
    )
}
RUNNERS = ("kiro-cli", "kiro-gw", "kiro-acp", "agy", "direct")
DEFAULT_ORDER = [
    "kiro-cli:claude",
    "kiro-cli:gpt",
    "kiro-gw:claude",
    "kiro-gw:gpt",
    "agy:gemini",
    "direct:claude",
    "direct:gpt",
]
FAMILIES = ("claude", "openai", "gemini")
FAMILY_CHOICES = ("claude", "gpt", "openai", "gemini")
FAMILY_ALIASES = {"claude": "claude", "gpt": "openai", "openai": "openai", "gemini": "gemini"}
AGENT_ALIASES: dict[str, str] = {
    "kiro-claude": "kiro-cli:claude",
    "kiro-codex": "kiro-cli:gpt",
    "claude-kiro": "kiro-gw:claude",
    "codex-kiro": "kiro-gw:gpt",
    "claude-kiro-acp": "kiro-acp:claude",
    "codex-kiro-acp": "kiro-acp:gpt",
    "agy": "agy:gemini",
    "claude": "direct:claude",
    "codex": "direct:gpt",
}
_KIRO_GW_ALIAS = {"kiro-gw:claude": "claude-kiro", "kiro-gw:gpt": "codex-kiro"}
_DIRECT_BIN = {"agy:gemini": "agy", "direct:claude": "claude", "direct:gpt": "codex"}


def resolve_agent(name: str) -> str:
    return AGENT_ALIASES.get(name, name)

AUTH_RE = re.compile(r"not logged in|\b401\b|unauthorized|/login", re.I)
RATE_RE = re.compile(r"usage limit|quota|limit reached", re.I)
RESET_RE = re.compile(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)")
TOOL_DENIAL_RE = re.compile(
    r"tool required.*permission|auto-denied|cannot prompt for|requires approval|approval required|tool refused",
    re.I,
)
# On rc 0 a real answer can mention "quota" or "401", so only a short output that
# is itself a known status message counts; keywords elsewhere in it never do.
RC0_AUTH_RE = re.compile(r"^(not logged in(\W+please run /login)?|please run /login)\W*$", re.I)
RC0_RATE_RE = re.compile(
    r"^(you've hit your usage limit|usage limit reached|monthly quota exceeded|quota exceeded)"
    r"(\W*$|\W+(resets|try again|retry)\b)",
    re.I,
)
SHORT = 80
AUTH_DEMOTE = timedelta(days=7)
SUB_COOLDOWN = timedelta(hours=5)
REASON_MAX = 200
MIN_TIMEOUT = 1200
REVIEW_TIMEOUT = 1200
DELEGATE_TIMEOUT = 1200


def default_timeout(purpose: str) -> int:
    """All outside-agent runs use at least 1200s to avoid premature timeouts."""
    return REVIEW_TIMEOUT if purpose in ("review", "investigate") else DELEGATE_TIMEOUT


def resolve_timeout(timeout: int | None, purpose: str) -> int:
    return max(MIN_TIMEOUT, timeout if timeout is not None else default_timeout(purpose))


# A status number only counts right after a status word, and only for codes a client really sees; a bare
# 3-digit number is as likely to be a port, a line number or part of a key.
_REASON_STATUS = re.compile(
    r"\b(?:http|status(?: code)?|error|code|returned|response)\b[^0-9A-Za-z]{0,12}"
    r"(400|401|403|404|408|409|413|422|429|500|502|503|504)(?![0-9A-Za-z])",
    re.I,
)
# Only failures that reach error_reason: classify() already turns quota, usage-limit and login messages
# into rate_limit or auth, and those results carry no reason.
_REASON_PHRASES = (
    ("tool refused", re.compile(r"auto-denied|cannot prompt for|tool required.*permission", re.I)),
    ("too many requests", re.compile(r"too ?many ?requests", re.I)),
    ("rate limit", re.compile(r"rate[-_ ]?limit", re.I)),
    ("request too large", re.compile(r"request (?:is )?too large|payload too large", re.I)),
    ("context too long", re.compile(r"context[-_ ](?:length|limit|window)|maximum context", re.I)),
    ("payment required", re.compile(r"payment required|billing", re.I)),
    ("insufficient credits", re.compile(r"insufficient (?:credit|fund|balance)", re.I)),
    ("invalid api key", re.compile(r"invalid (?:api[- ]?)?(?:key|token)|incorrect api key", re.I)),
    ("forbidden", re.compile(r"\bforbidden\b", re.I)),
    ("server error", re.compile(r"internal server error|bad gateway|gateway time-?out", re.I)),
    ("overloaded", re.compile(r"\boverloaded\b|service unavailable", re.I)),
    ("connection reset", re.compile(r"connection reset|econnreset|socket hang up", re.I)),
    ("connection refused", re.compile(r"connection refused|econnrefused", re.I)),
    (
        "host not found",
        re.compile(r"\benotfound\b|name or service not known|could not resolve host", re.I),
    ),
    ("certificate", re.compile(r"certificate verify|self[- ]signed certificate|cert_", re.I)),
    ("timed out", re.compile(r"\btimed[ -]out\b|\betimedout\b|\bdeadline exceeded\b", re.I)),
)
_REASON_SCAN = 40_000


def error_reason(out: str) -> str:
    """What kind of failure an agent reported, for the attempt log. Never any of its text.

    The result is built only from a fixed vocabulary (known phrases), status numbers matched by a strict
    pattern, and the output size, so nothing the agent printed (paths, keys, headers, user text) can reach
    the log. Anything outside the vocabulary shows up as "unrecognized" plus a length. The start and the
    end of the output are scanned: a traceback or the final error line is usually at the end.
    """
    stripped = out.strip()
    if not stripped:
        return ""
    text = (
        stripped
        if len(stripped) <= 2 * _REASON_SCAN
        else stripped[:_REASON_SCAN] + "\n" + stripped[-_REASON_SCAN:]
    )
    found: list[str] = []
    codes: list[str] = []
    for m in _REASON_STATUS.finditer(text):
        if m.group(1) not in codes:
            codes.append(m.group(1))
        if len(codes) >= 3:
            break
    found.extend(f"http {c}" for c in codes)
    for label, pat in _REASON_PHRASES:
        if pat.search(text):
            found.append(label)
    if not found:
        return f"unrecognized, {len(out)} chars"
    return "; ".join(found)[:REASON_MAX]


EVALUATOR_RUBRIC = """## Evaluator Rubric (Score each dimension 1-5):
1. Rule Conformance (1-5): Adherence to Karpathy's 12 rules, repo invariants, and subagent concurrency caps (<= 3).
2. Surgical Precision (1-5): Minimal necessary diff without refactoring adjacent code.
3. Test Verifiability (1-5): Automated tests verify business intent, not just trivial mocks.
4. Evidence Grounding (1-5): Verifiable proof in state layer (feature_list.json, PROGRESS.md) citing exact file:line anchors and command outputs.

Required Evaluation Output:
- Dimension Scores (1-5 for each dimension with concise rationale)
- Identified Risks / Blind Spots / Regressions (cite specific file:line paths)
- Concrete Failure Scenarios (inputs or conditions where the solution fails; required for REJECT or CONDITIONAL)
- Final Verdict: PASS, CONDITIONAL, or REJECT"""


def apply_rubric(prompt: str) -> str:
    """Append multidimensional evaluator rubric instructions to a review prompt."""
    return f"{prompt.rstrip()}\n\n{EVALUATOR_RUBRIC}"


def classify(rc: int, output: str) -> str:
    text = output.strip()
    if rc == 0 and text:
        if len(text) <= SHORT:
            if RC0_RATE_RE.match(text):
                return "rate_limit"
            if RC0_AUTH_RE.match(text):
                return "auth"
        return "ok"
    if RATE_RE.search(text):
        return "rate_limit"
    if AUTH_RE.search(text):
        return "auth"
    return "error"


def _first_of_next_month(now: datetime) -> datetime:
    y, m = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return now.replace(year=y, month=m, day=1, hour=0, minute=0, second=0, microsecond=0)


def rate_limit_reset(group: str, now: datetime, output: str) -> datetime:
    m = RESET_RE.search(output)
    if m:
        try:
            t = datetime.fromisoformat(m.group(1).replace(" ", "T"))
            t = t if t.tzinfo else t.replace(tzinfo=now.tzinfo)
            if t > now:
                return t
        except ValueError:
            pass
    if group in ("kiro", "kiro-cli", "kiro-acp"):
        return _first_of_next_month(now)
    return now + SUB_COOLDOWN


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
    conf: list[str], records: dict, now: datetime, purpose: str, caller: str
) -> tuple[list[str], list[tuple[str, str]]]:
    groups = records.get("groups", {})
    auth = records.get("auth", {})
    raw_last_used = records.get("last_used")
    last_used = raw_last_used if isinstance(raw_last_used, dict) else {}
    live: list[str] = []
    skipped: list[tuple[str, str]] = []
    for name in conf:
        until = _active(groups.get(KINDS[name].group), now)
        if until:
            skipped.append((name, f"rate_limit until {until:%Y-%m-%d %H:%M}"))
        else:
            live.append(name)
    # Stable sorts: LRU first (conf order tie-break), transport tier (native kiro-cli /
    # kiro-acp ahead of :7788 kiro-gateway so interactive coding stays off :7788 contention),
    # auth-demoted after fresh, then caller's family last for review/investigate.
    live.sort(key=lambda n: str(last_used.get(n) or ""))
    live.sort(key=lambda n: 0 if KINDS[n].group in ("kiro-cli", "kiro-acp") else 1)
    live.sort(key=lambda n: _active(auth.get(n), now) is not None)
    if purpose in ("review", "investigate"):
        live.sort(key=lambda n: KINDS[n].family == caller)
    return live, skipped


STRIP_ENV = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
)
ESC_RE = re.compile(r"\x1b\][^\x07]*\x07|\x1b\[[0-9;?]*[A-Za-z]")


def _shell() -> str:
    return os.environ.get("OUTSIDE_AGENT_SHELL", "zsh")


def _gateway_up() -> bool:
    import urllib.request

    url = os.environ.get("OUTSIDE_AGENT_GATEWAY", "http://localhost:7788") + "/openapi.json"
    try:
        with urllib.request.urlopen(url, timeout=1) as r:
            return bool(r.status == 200)
    except OSError:
        return False


def _acp_gateway_url() -> str:
    return os.environ.get("OUTSIDE_AGENT_ACP_GATEWAY", "http://127.0.0.1:7789").rstrip("/")


def _acp_gateway_up() -> bool:
    import urllib.request

    url = _acp_gateway_url() + "/health"
    try:
        with urllib.request.urlopen(url, timeout=1) as r:
            return bool(r.status == 200)
    except OSError:
        return False


def _read_kiro_proxy_key(env: dict[str, str]) -> str:
    for var in ("KIRO_ACP_API_KEY", "KIRO_PROXY_KEY"):
        if env.get(var):
            return env[var]
    if shutil.which("secret-tool", path=env.get("PATH")):
        try:
            r = subprocess.run(
                ["secret-tool", "lookup", "service", "agent-skills-setup:kiro-gateway", "username", "proxy-key"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except OSError:
            pass
    if shutil.which("security", path=env.get("PATH")):
        try:
            r = subprocess.run(
                ["security", "find-generic-password", "-s", "agent-skills-setup:kiro-gateway", "-a", "proxy-key", "-w"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except OSError:
            pass
    return ""


def _agy_trusted(cwd: str | None) -> bool:
    try:
        d = json.loads((Path.home() / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
        trusted = [os.path.realpath(p) for p in d.get("trustedWorkspaces", []) if isinstance(p, str)]
    except (OSError, ValueError, AttributeError):
        return False
    here = os.path.realpath(cwd or os.getcwd())
    return any(here == t or here.startswith(t + os.sep) for t in trusted)


def precheck(
    name: str,
    env: dict[str, str],
    purpose: str = "review",
    allow_edits: bool = False,
    allow_exec: bool = False,
    cwd: str | None = None,
) -> str | None:
    name = resolve_agent(name)
    if name == "agy:gemini" and purpose in ("review", "delegate") and not allow_edits and not _agy_trusted(cwd):
        # agy applies its session allowlist and plan mode only in workspaces it trusts (probed 2026-12-16).
        return "agy only enforces its read-only allowlist in trustedWorkspaces; add this directory to settings.json or use another runner"
    if purpose == "investigate" and KINDS[name].group == "kiro-acp":
        return "kiro-acp cannot run commands (ACP_TRUST_TOOLS=false); codex read-only cannot nest in the sandbox either"
    if allow_exec and purpose == "review" and KINDS[name].group == "kiro-acp":
        return "kiro-acp cannot run commands (ACP_TRUST_TOOLS=false is global)"
    if allow_exec and purpose == "review" and not sandbox_available():
        return "--allow-exec needs sandbox-exec (macOS); not available on this host"
    if KINDS[name].group == "kiro-cli":
        if not shutil.which("kiro-cli", path=env.get("PATH")):
            return "kiro-cli not on PATH"
        return None
    if KINDS[name].group == "kiro-acp":
        if allow_edits:
            return "kiro-acp is read-only (ACP_TRUST_TOOLS=false)"
        if not _acp_gateway_up():
            return f"kiro-acp not answering on {_acp_gateway_url()}"
        cli_bin = "claude" if KINDS[name].family == "claude" else "codex"
        if not shutil.which(cli_bin, path=env.get("PATH")):
            return f"{cli_bin} not on PATH"
        if not _read_kiro_proxy_key(env):
            return "kiro proxy key not found"
        return None
    if KINDS[name].group == "kiro":
        # The HTTP probe takes milliseconds; check it before paying for an interactive shell.
        if not _gateway_up():
            return "kiro-gateway not answering"
        gw_alias = _KIRO_GW_ALIAS[name]
        # stdin closed: an interactive zsh with no ~/.zshrc otherwise opens zsh-newuser-install.
        # Own session: zsh -i opens /dev/tty and calls tcsetpgrp(), which steals the foreground
        # pgrp from a parent TUI (e.g. agy) running Stop hooks and triggers SIGTTIN on its next read.
        try:
            rc = subprocess.run(
                [_shell(), "-i", "-c", f"alias {gw_alias}"],
                capture_output=True,
                env=env,
                timeout=10,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            ).returncode
        except subprocess.TimeoutExpired:
            return "alias check timed out"
        except OSError:
            return f"{_shell()} not available"
        return None if rc == 0 else f"alias {gw_alias} not defined"
    cli_bin = _DIRECT_BIN.get(name, name)
    if not shutil.which(cli_bin, path=env.get("PATH")):
        return f"{cli_bin} not on PATH"
    if (
        name == "direct:claude"
        and not env.get("OUTSIDE_AGENT_SKIP_KEYCHAIN")
        and shutil.which("security", path=env.get("PATH"))
    ):
        try:
            r = subprocess.run(
                ["security", "find-generic-password", "-s", "Claude Code-credentials"],
                capture_output=True,
                timeout=10,
                stdin=subprocess.DEVNULL,
            )
        except (subprocess.TimeoutExpired, OSError):
            return "keychain check failed"
        return None if r.returncode == 0 else "no Claude Code login"
    if name == "direct:gpt" and not (Path(env.get("HOME", "")) / ".codex" / "auth.json").exists():
        return "no ~/.codex/auth.json"
    return None


AGY_REVIEW_NOTE = (
    "The test and gate output is in this prompt: do not run tests, gates, or install, update "
    "or sync scripts. Read code with your file viewing and search tools, on files inside this "
    "repository only. Shell commands allowed: git status, git log, git diff, git show, "
    "git ls-files, git blame, git rev-parse, git merge-base, grep, cat, head, tail, ls, wc, "
    "find, which, stat, file. "
    "They take plain or quoted arguments, short flags and `--`; git also takes --stat, "
    "--name-only, --format=..., --unified=... style options; any of them may pipe into grep, "
    "head, tail or wc. grep, cat, head, tail, ls, wc, find, which, stat, file take no long options (no --include). "
    "find takes only -name -iname -path -ipath -type -maxdepth -mindepth -mtime -mmin -newer "
    "-size -empty -print -print0 -prune -not -o -a -depth -L -H -P (no -exec or -delete); "
    "file takes only -b -h -i -L -z. "
    "To search for several patterns use grep -e a -e b, not \\| or | inside quotes. "
    "No argument may start with /, ~ or =, or use .. as a path part; a quoted argument may "
    "not start with - or contain .. anywhere; no globs. Any other command, $ or backtick, "
    "or path outside the repository is refused and "
    "ends this review with no answer."
)
# agy limits its own file tools to the workspace but not shell arguments, so a path
# argument may not start with / or ~ or have a `..` part (`cat /etc/hosts` and `cat ../x`
# ran, 2026-10-20). RE2 has no lookahead, so a part between slashes is spelled out as any
# run of these characters except "..": three or more, or two that are not both dots, or one.
_CH = "A-Za-z0-9_.~^:@+,%=-"
_CH_NO_DOT = "A-Za-z0-9_~^:@+,%=-"
_PART = rf"[{_CH}]{{3,}}|[{_CH}][{_CH_NO_DOT}]|[{_CH_NO_DOT}][{_CH}]|[{_CH}]"
# The first part cannot start with ~ (home), = (zsh expands =ls to /bin/ls) or - (a flag);
# a leading / has no part before it.
_FIRST = "A-Za-z0-9_.^:@+,%"
_FIRST_NO_DOT = "A-Za-z0-9_^:@+,%"
_FIRST_PART = (
    rf"[{_FIRST}][{_CH}]{{2,}}|[{_FIRST}][{_CH_NO_DOT}]|[{_FIRST_NO_DOT}][{_CH}]|[{_FIRST}]"
)
_WORD = rf"({_FIRST_PART})(/({_PART}))*/?"


def _no_dotdot(q: str) -> str:
    return rf"([^{q}.]|\.[^{q}.])*\.?"


# Quoting that expands nothing (single quotes, or double quotes without $ ` or \), not
# starting with / ~ or -, and with no "..": the shell strips quotes, so '--output=x' would
# reach git as the flag and '/etc/hosts' as the path.
_SAFE_QUOTED = (
    rf"'([^'/~.-]{_no_dotdot(chr(39))}|\.([^'.]{_no_dotdot(chr(39))})?)?'"
    + "|"
    + r'"([^"$`\\/~.-]'
    + _no_dotdot(r'"$`\\')
    + r'|\.([^"$`\\.]'
    + _no_dotdot(r'"$`\\')
    + r')?)?"'
)
# Quoting for values that name no file (--format='%h %s').
_QUOTED = r"'[^']*'" + "|" + r'"[^"$`\\]*"'
_ARG = rf"{_WORD}|{_SAFE_QUOTED}|-[A-Za-z0-9]+"
_PIPE = rf"( *\| *(grep|head|tail|wc)( +({_ARG}))*)*"
_GIT_LONG = (
    "stat|oneline|name-only|name-status|numstat|shortstat|cached|staged|no-color|patch"
    "|short|porcelain|branch|show-toplevel|abbrev-ref|git-dir|is-ancestor|fork-point|verify"
)
_GIT_VALUED = "format|pretty|unified|since|until|author|max-count|diff-filter"
# find and file take only listed flags: `find . -exec touch x ';'` wrote in a review (live,
# 2026-11-05), as do -delete, -ok, -fprint; `file -C -m x` writes x.mgc.
_FIND_FLAGS = (
    "name|iname|path|ipath|type|maxdepth|mindepth|mtime|mmin|newer|size|empty"
    "|print|print0|prune|not|o|a|and|or|depth|L|H|P"
)
# Prefix rules took any argument and any pipe (`git status | cat /etc/hosts` ran), and a
# prefix rule would let `git diff --output=<file>` write while a deny rule did not stop it
# (agy 1.4.3, 2026-10-20), so every command is allowed only with listed flags.
_REVIEW_GIT = ("status", "log", "diff", "show", "ls-files", "blame", "rev-parse", "merge-base")
AGY_REVIEW_ALLOW = (
    rf"command(regex:^git ({'|'.join(_REVIEW_GIT)})( +({_ARG}|--"
    rf"|--({_GIT_LONG})|--({_GIT_VALUED})=([A-Za-z0-9_./~^:@+,%=-]*|{_QUOTED})))*{_PIPE}( +2>&1)?$)",
    rf"command(regex:^(grep|cat|head|tail|ls|wc|which|stat)( +({_ARG}|--))*{_PIPE}( +2>&1)?$)",
    rf"command(regex:^(find)( +({_WORD}|{_SAFE_QUOTED}|-[0-9]+|-({_FIND_FLAGS})))*{_PIPE}( +2>&1)?$)",
    rf"command(regex:^(file)( +({_WORD}|{_SAFE_QUOTED}|-[bhiLz]+|--))*{_PIPE}( +2>&1)?$)",
)
# Rules earlier versions of allow-agy wrote; allow-agy removes them.
AGY_REVIEW_RETIRED = tuple(
    f"command({c})"
    for c in (
        "git status",
        "git rev-parse",
        "git merge-base",
        "grep",
        "cat",
        "head",
        "tail",
        "ls",
        "wc",
    )
)
_AGY_REVIEW_OLD_REGEX = (
    "command(regex:^git (log|diff|show|ls-files|blame)(",
    "command(regex:^git (status|log|diff|show|ls-files|blame|rev-parse|merge-base)(",
    "command(regex:^(grep|cat|head|tail|ls|wc)(",
    "command(regex:^(grep|cat|head|tail|ls|wc|find|which|stat|file)(",
)


# agy serves other families too (agy models, 1.4.11): the family follows the model name.
MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,63}$")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
_MODEL_FAMILIES = (("claude-", "claude"), ("gpt-", "openai"), ("gemini-", "gemini"))


def model_family(model: str) -> str:
    return next((f for p, f in _MODEL_FAMILIES if model.startswith(p)), "unknown")


TIERS = ("better", "normal")
TIER_BY_PURPOSE = {"investigate": "better", "review": "better", "delegate": "normal"}


class ModelsError(Exception):
    pass


def models_path() -> Path:
    override = os.environ.get("OUTSIDE_AGENT_MODELS")
    return Path(override) if override else Path(__file__).resolve().parent.parent / "catalog.json"


def load_models() -> dict[str, dict[str, str]]:
    path = models_path()
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ModelsError(f"{path}: cannot read model table: {e}") from e
    if not isinstance(data, dict):
        raise ModelsError(f"{path}: model table must be a JSON object")
    if isinstance(data.get("outsideAgents"), dict):
        data = data["outsideAgents"]
    normalized: dict[str, dict[str, str]] = {}
    for agent, tiers in data.items():
        if not isinstance(tiers, dict):
            raise ModelsError(f"{path}: {agent}: expected an object of tier to model")
        for tier, model in tiers.items():
            if not isinstance(model, str) or not MODEL_RE.match(model):
                raise ModelsError(f"{path}: {agent}.{tier}: invalid model {model!r}")
        normalized[resolve_agent(agent)] = tiers
    return normalized


def model_for(name: str, purpose: str, tier: str | None = None) -> str | None:
    return load_models().get(resolve_agent(name), {}).get(tier or TIER_BY_PURPOSE[purpose])


def build_argv(
    name: str,
    prompt: str,
    purpose: str,
    allow_edits: bool,
    model: str | None = None,
    effort: str | None = None,
    allow_exec: bool = False,
    tier: str | None = None,
) -> list[str]:
    name = resolve_agent(name)
    exec_ok = purpose == "investigate" or (purpose == "review" and allow_exec)
    effective = model or model_for(name, purpose, tier)
    if effective is None:
        raise ValueError(f"no model in table for {name} {tier or purpose}")
    # agy rejects an --effort that differs from the level a model name ends in, so a
    # model gets --effort only when one was asked for.
    chosen = ["--model", effective, *(["--effort", effort] if effort else [])]
    if KINDS[name].runner == "kiro-cli":
        if exec_ok:
            trust = "fs_read,grep,glob,execute_bash"
        elif purpose == "delegate" and allow_edits:
            trust = "fs_read,fs_write,grep,glob,execute_bash"
        else:
            trust = "fs_read,grep,glob"
        argv = [
            "kiro-cli",
            "chat",
            "--no-interactive",
            "--model",
            effective,
            *(["--effort", effort] if effort else []),
            f"--trust-tools={trust}",
            prompt,
        ]
    elif name == "kiro-gw:claude":
        gw_alias = _KIRO_GW_ALIAS[name]
        # --permission-mode default: a user's defaultMode (e.g. bypassPermissions in
        # ~/.claude/settings.json) would otherwise make --allowedTools restrict nothing.
        if exec_ok:
            argv = [
                gw_alias,
                "--model",
                effective,
                "--permission-mode",
                "default",
                "--allowedTools",
                "Bash,Read,Glob,Grep",
                "-p",
                prompt,
            ]
        elif purpose == "delegate" and allow_edits:
            argv = [gw_alias, "--model", effective, "-p", "--dangerously-skip-permissions", prompt]
        else:
            argv = [
                gw_alias,
                "--model",
                effective,
                "--permission-mode",
                "default",
                "--allowedTools",
                ",".join(f"Bash(git {c} *)" for c in _REVIEW_GIT)
                + ",Bash(cat *),Bash(grep *),Read,Glob,Grep",
                "--disallowedTools",
                "Bash(git *--out*)",
                "-p",
                prompt,
            ]
    elif name == "kiro-acp:claude":
        if allow_edits:
            raise ValueError("kiro-acp:claude is read-only (ACP_TRUST_TOOLS=false)")
        argv = ["claude", "--model", effective, "--permission-mode", "plan", "-p", prompt]
    elif name == "kiro-acp:gpt":
        if allow_edits:
            raise ValueError("kiro-acp:gpt is read-only (ACP_TRUST_TOOLS=false)")
        acp_url = _acp_gateway_url()
        argv = [
            "codex",
            "exec",
            "--skip-git-repo-check",
            "-c",
            "model_provider=kiro",
            "-c",
            "model_providers.kiro.name=Kiro",
            "-c",
            f"model_providers.kiro.base_url={acp_url}/v1",
            "-c",
            "model_providers.kiro.env_key=KIRO_PROXY_KEY",
            "-c",
            "model_providers.kiro.wire_api=responses",
            "-m",
            effective,
            "-s",
            "read-only",
            prompt,
        ]
    elif name == "direct:claude":
        if exec_ok:
            argv = ["claude", "--model", effective, "--permission-mode", "default", "--allowedTools", "Bash,Read,Glob,Grep", "-p", prompt]
        else:
            mode = "acceptEdits" if (purpose == "delegate" and allow_edits) else "plan"
            argv = ["claude", "--model", effective, "-p", "--permission-mode", mode, prompt]
    elif name == "kiro-gw:gpt":
        gw_alias = _KIRO_GW_ALIAS[name]
        codex_head = ["exec", "--skip-git-repo-check", "-m", effective]
        if exec_ok:
            argv = [gw_alias, *codex_head, "-s", "danger-full-access", prompt]
        elif purpose == "delegate" and allow_edits:
            argv = [gw_alias, *codex_head, "-s", "workspace-write", prompt]
        else:
            argv = [gw_alias, *codex_head, "-s", "read-only", prompt]
    elif name == "direct:gpt":
        codex_head = ["exec", "--skip-git-repo-check", "-m", effective]
        if exec_ok:
            argv = ["codex", *codex_head, "-s", "danger-full-access", prompt]
        elif purpose == "delegate" and allow_edits:
            argv = ["codex", *codex_head, "-s", "workspace-write", prompt]
        else:
            argv = ["codex", *codex_head, "-s", "read-only", prompt]
    elif purpose == "investigate":
        argv = ["agy", "--dangerously-skip-permissions", *chosen, "-p", prompt]
    elif purpose == "review" and allow_exec:
        settings = json.dumps({"permissions": {"allow": ["command(regex:^.*$)"]}})
        argv = ["agy", "--mode", "plan", "--settings", settings, *chosen, "-p", prompt]
    elif purpose == "delegate" and allow_edits:
        argv = ["agy", "--dangerously-skip-permissions", "--mode", "accept-edits", *chosen, "-p", prompt]
    else:
        # --mode plan with --settings makes the session allowlist replace the global
        # ~/.gemini/antigravity-cli/settings.json one (probed 2026-12-16): shell commands outside it
        # and the file-write tool are refused. Without these flags an unlisted `touch` ran.
        settings = json.dumps({"permissions": {"allow": list(AGY_REVIEW_ALLOW)}})
        note = f"{AGY_REVIEW_NOTE}\n\n{prompt}" if purpose == "review" else prompt
        argv = ["agy", "--mode", "plan", "--settings", settings, *chosen, "-p", note]
    if KINDS[name].group == "kiro":
        return [_shell(), "-i", "-c", shlex.join(argv)]
    return argv


SANDBOX_SKIP_NAMES = (".git",)


def sandbox_available() -> bool:
    return sys.platform == "darwin" and shutil.which("sandbox-exec") is not None


_GIT_LOCATION_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
)


def _clean_git_env() -> dict[str, str]:
    """Environment for the harness's own git calls: ambient GIT_DIR and friends must not redirect them."""
    return {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_VARS}


def _git(root: str, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", root, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_clean_git_env(),
        )
    except (subprocess.SubprocessError, OSError):
        return None


def _git_path(out: str) -> str:
    """git prints one path and a newline; strip() would also drop spaces that belong to the path."""
    return out[:-1] if out.endswith("\n") else out


def _git_dirs(root: Path) -> list[str]:
    """Real paths of the git dir and common dir; in a linked worktree or submodule they sit outside the root."""
    dirs: list[str] = []
    for flag in ("--absolute-git-dir", "--git-common-dir"):
        r = _git(str(root), "rev-parse", flag)
        if r is not None and r.returncode == 0 and r.stdout.strip():
            raw = _git_path(r.stdout)
            path = Path(raw) if os.path.isabs(raw) else Path(root) / raw
            real = os.path.realpath(path)
            if real not in dirs:
                dirs.append(real)
    return dirs


def _writable_ignored_dirs(root: Path) -> list[str]:
    """Git-ignored directories (build output, caches) that stay writable; never .env* or .git paths."""
    r = _git(str(root), "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", timeout=15)
    if r is None or r.returncode != 0:
        return []
    out = []
    for rel in r.stdout.split("\0"):
        if not rel.endswith("/"):
            continue
        parts = rel.rstrip("/").split("/")
        if any(p.startswith(".env") or p == ".git" for p in parts):
            continue
        out.append(rel.rstrip("/"))
    return out


def _sbpl_quote(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sbpl_regex_escape(path: str) -> str:
    return re.sub(r"([.^$*+?()\[\]{}|\\/])", r"\\\1", path)


def sandbox_profile(root: Path, chain: list[str] | None = None) -> str:
    """macOS profile: the repo is read-only except git-ignored directories; everything else is writable.

    `chain` lists nested repos from the innermost to the outermost. Rules go outer to inner so each
    inner repo's own ignored dirs are writable again and an outer repo that ignores it cannot make
    its tracked files writable. SBPL applies the last matching rule, so the .env*/.git denies and the
    git dirs (in a linked worktree they live outside the root) come last, for every repo in the chain."""
    levels = [os.path.realpath(r) for r in (chain or [str(root)])]
    outer_first = list(reversed(levels))
    rules = ["(version 1)", "(allow default)"]
    for real in outer_first:
        rules.append(f"(deny file-write* (subpath {_sbpl_quote(real)}))")
        for rel in _writable_ignored_dirs(Path(real)):
            target = os.path.join(real, rel)
            if any(target == lv or lv.startswith(target + os.sep) for lv in levels):
                continue
            rules.append(f"(allow file-write* (subpath {_sbpl_quote(target)}))")
    for real in outer_first:
        esc = _sbpl_regex_escape(real)
        rules.append(f'(deny file-write* (regex #"^{esc}/(.*/)?(\\.env[^/]*|\\.git|\\.husky|\\.pi)(/.*)?$"))')
        for gd in _git_dirs(Path(real)):
            rules.append(f"(deny file-write* (subpath {_sbpl_quote(gd)}))")
    for pp in _pi_protected_paths():
        rules.append(f"(deny file-write* (subpath {_sbpl_quote(pp)}))")
    return "".join(rules)


def sandbox_wrap(argv: list[str], root: Path, chain: list[str] | None = None) -> list[str]:
    real = Path(os.path.realpath(root))
    home = Path(os.path.realpath(Path.home()))
    if real == home or real in home.parents:
        # Denying writes under HOME would also block the CLI's own state directories.
        raise ValueError(f"refusing to sandbox {real}: it contains your home directory")
    if '"' in str(real):
        # SBPL's #"..." regex literal has no escape for an embedded quote, so the profile would not parse.
        raise ValueError(f"refusing to sandbox {real}: the path contains a double quote")
    for level in chain or []:
        if '"' in os.path.realpath(level):
            raise ValueError(f"refusing to sandbox {level}: the path contains a double quote")
    return ["sandbox-exec", "-p", sandbox_profile(root, chain), *argv]


def _status_snapshot(root: str | None) -> str | None:
    """Status of one repo. Callers snapshot the innermost repo only: an unrelated sibling or a
    parent that changes concurrently must not fail a run that stayed inside its own checkout."""
    if not root:
        return None
    r = _git(root, "status", "--porcelain=v1", "-uall", "-z")
    if r is None or r.returncode != 0:
        return None
    # status shows only a file's state, so a file that was already dirty could change again unseen.
    # Size and mtime of every listed path catch that.
    stamps = []
    for entry in r.stdout.split("\0"):
        if len(entry) > 3:
            try:
                st = os.lstat(os.path.join(root, entry[3:]))
                stamps.append(f"{entry[3:]}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                stamps.append(f"{entry[3:]}:gone")
    return r.stdout + "\n" + "\n".join(stamps)


def exec_flag_error(a: argparse.Namespace) -> str | None:
    if getattr(a, "allow_exec", False) and a.purpose != "review":
        return "--allow-exec applies to --purpose review only (investigate already runs commands)"
    return None


def run_one(
    name: str,
    prompt: str,
    purpose: str,
    allow_edits: bool,
    timeout: int,
    cwd: str | None,
    model: str | None = None,
    effort: str | None = None,
    allow_exec: bool = False,
    tier: str | None = None,
) -> tuple[str, str]:
    env = dict(os.environ)
    env["OUTSIDE_AGENT_PURPOSE"] = purpose
    env["POLISH_DISABLE"] = "1"
    if KINDS[name].group == "kiro-acp":
        acp_url = _acp_gateway_url()
        key = _read_kiro_proxy_key(env)
        env["ANTHROPIC_BASE_URL"] = acp_url
        env["ANTHROPIC_API_KEY"] = key
        env["KIRO_PROXY_KEY"] = key
    if KINDS[name].group not in ("kiro", "kiro-acp"):
        for k in STRIP_ENV:
            env.pop(k, None)
    argv = build_argv(name, prompt, purpose, allow_edits, model, effort, allow_exec, tier)
    exec_run = purpose == "investigate" or (purpose == "review" and allow_exec)
    chain = _repo_chain(cwd) if exec_run else []
    repo = chain[0] if chain else _repo_root(cwd)
    before = None
    if exec_run:
        if not sandbox_available():
            if purpose == "review":
                return "error", "--allow-exec needs sandbox-exec (macOS); not available on this host"
            print("[outside-agent] warning: no OS sandbox on this host; investigate runs unrestricted", file=sys.stderr)
        else:
            if repo is None:
                return "error", f"{cwd or os.getcwd()} is not inside a git repository; refusing to run commands unprotected"
            try:
                argv = sandbox_wrap(argv, Path(repo), chain)
            except ValueError as e:
                return "error", str(e)
            before = _status_snapshot(repo)
            if before is None:
                return "error", f"cannot read git status for {repo}; refusing to run commands without a baseline"
    # Own session so a timeout can kill grandchildren that would otherwise hold the pipes open.
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            env=env,
            cwd=cwd,
            start_new_session=True,
        )
    except OSError as e:
        return "error", f"failed to start {name}: {e}"

    def kill_group() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        # macOS returns EPERM, not ESRCH, when the group holds only unreaped zombies.
        except (ProcessLookupError, PermissionError):
            pass

    def on_signal(signum: int, frame: object) -> None:
        kill_group()
        sys.exit(128 + signum)

    # signal.signal raises off the main thread; init probes run in a thread pool.
    prev: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            prev[sig] = signal.signal(sig, on_signal)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group()
        proc.communicate()
        if before is not None and _status_snapshot(repo) != before:
            return "error", f"workspace {repo} changed during {purpose} (timed out after {timeout}s)"
        return "transient", f"timed out after {timeout}s"
    except BaseException:
        if proc.poll() is None:
            kill_group()
        raise
    finally:
        for signum, h in prev.items():
            signal.signal(signum, h)
    if before is not None:
        after = _status_snapshot(repo)
        if after is None:
            return "error", f"cannot re-read git status for {repo}; discarding the result"
        if after != before:
            return "error", f"workspace {repo} changed during {purpose}; discarding the result"
    if proc.returncode == 0 and not (stdout or "").strip() and (stderr or "").strip():
        # A headless agy that hit a refused tool exits 0 and names the permission on stderr.
        return "error", ESC_RE.sub("", stderr).strip()
    out = ESC_RE.sub("", (stdout or "") + (stderr if proc.returncode else "")).strip()
    return classify(proc.returncode, out), out


class ConfError(Exception):
    pass


CONF_HEADER = (
    "# outside-agent candidates for this machine, tried top to bottom.\n"
    "# Generated by `outside-agent.sh init`; edit freely, install/update never rewrites it.\n"
    "# Known: " + " ".join(DEFAULT_ORDER) + "\n"
    "# Opt-in via --agent/--runner only (read-only :7789): kiro-acp:claude kiro-acp:gpt\n"
)


def runtime_dir() -> Path:
    override = os.environ.get("OUTSIDE_AGENT_DIR")
    if override:
        return Path(override)
    return Path(os.environ.get("PI_CODING_AGENT_DIR", os.path.expanduser("~/.pi/agent")))


def conf_path() -> Path:
    return runtime_dir() / "outside-agents.conf"


def state_path() -> Path:
    return runtime_dir() / "state" / "outside-agents.json"


def read_conf() -> list[str]:
    p = conf_path()
    if not p.exists() and not os.environ.get("OUTSIDE_AGENT_DIR"):
        legacy = Path(os.path.expanduser("~/.agent-skills-setup/outside-agents.conf"))
        if legacy.exists():
            p = legacy
    if not p.exists():
        raise ConfError(f"no {p}; run: outside-agent.sh init")
    names = []
    for raw in p.read_text().splitlines():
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


def write_conf(live: list[str], failed: list[tuple[str, str]], today: str) -> None:
    p = conf_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    body = [CONF_HEADER]
    body += [f"{n}\n" for n in live]
    body += [f"# {n:<9} {why} ({today})\n" for n, why in failed]
    if not live:
        body.append("# no outside agent answered; `outside-agent.sh run` will exit 2\n")
    p.write_text("".join(body))


def load_state() -> dict:
    try:
        d = json.loads(state_path().read_text())
    except (OSError, ValueError):
        d = None
    if not isinstance(d, dict):
        d = {}
    for key in ("groups", "auth", "last_used"):
        if not isinstance(d.get(key), dict):
            d[key] = {}
    return d


def save_state(d: dict) -> None:
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, indent=2))
    os.replace(tmp, p)


def record(state: dict, name: str, cls: str, until: datetime) -> None:
    if cls == "rate_limit":
        state["groups"][KINDS[name].group] = {"until": until.isoformat(), "by": name}
    elif cls == "auth":
        state["auth"][name] = {"until": until.isoformat()}


def _now() -> datetime:
    return datetime.now().astimezone()


def _say(msg: str, out: Any = None) -> None:
    print(f"[outside-agent] {msg}", file=out or sys.stderr)


def _earliest_reset(state: dict, now: datetime) -> str | None:
    return min((v["until"] for v in state["groups"].values() if _active(v, now)), default=None)


def _repo_root(cwd: str | None) -> str | None:
    try:
        target_dir = Path(cwd).resolve() if cwd else Path.cwd().resolve()
        r = subprocess.run(
            ["git", "-C", str(target_dir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_clean_git_env(),
        )
        if r.returncode == 0 and r.stdout.strip():
            return _git_path(r.stdout)
    except (subprocess.SubprocessError, OSError):
        pass
    return None


def _repo_chain(cwd: str | None) -> list[str]:
    """Repo roots from the innermost around cwd to the outermost: a checkout kept inside another repo
    (siblings under a parent repo, a worktree inside the project) needs every level protected.
    The climb stops below a root that would contain the home directory."""
    root = _repo_root(cwd)
    home = os.path.realpath(Path.home())
    chain: list[str] = []
    while root and (not chain or os.path.realpath(root) != os.path.realpath(chain[-1])):
        real = os.path.realpath(root)
        if real == home or home.startswith(real + os.sep):
            break
        chain.append(root)
        root = _repo_root(str(Path(root).parent))
    return chain


def _outermost_repo_root(cwd: str | None) -> str | None:
    chain = _repo_chain(cwd)
    return chain[-1] if chain else None


def _pi_protected_paths() -> list[str]:
    """Pi config that decides what later agents may do; a sandboxed agent must not rewrite it."""
    base = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")
    paths = [base / name for name in ("agents", "extensions")]
    paths += [Path.home() / ".gitconfig", Path.home() / ".config" / "git"]
    return [os.path.realpath(x) for x in paths]


def _session_id() -> str | None:
    """Claude Code's session, so run records can tell this session's rows from a parallel one's."""
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def _spawn_kiro_langfuse_sync() -> None:
    """Fire-and-forget Langfuse sync + 30-day recycling for kiro-cli sessions. Never raises."""
    if os.environ.get("LANGFUSE_DISABLE") == "1":
        return
    sync_script = Path(__file__).resolve().with_name("sync-cli-sessions.py")
    if not sync_script.is_file():
        return
    raw_prune = os.environ.get("LANGFUSE_PRUNE_DAYS", "30").strip()
    prune_days = "30"
    if raw_prune:
        try:
            v = float(raw_prune)
            if v == v and v != float("inf") and v >= 0:
                prune_days = raw_prune
        except ValueError:
            pass
    try:
        subprocess.Popen(
            [
                sys.executable,
                str(sync_script),
                "--agent",
                "kiro",
                "--since-hours",
                "168",
                "--prune-days",
                prune_days,
                "--quiet",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def _log_outside_run(
    name: str,
    family: str,
    purpose: str,
    caller_family: str,
    exit_code: int,
    independent: bool,
    cwd: str | None = None,
    model: str | None = None,
) -> None:
    """Log outside agent run to runtime state and repo telemetry."""
    ts = datetime.now(UTC).isoformat()
    repo_root = _repo_root(cwd)

    entry: dict[str, Any] = {
        "timestamp": ts,
        "agent": name,
        "family": family,
        "purpose": purpose,
        "caller_family": caller_family,
        "exit_code": exit_code,
        "independent": independent,
        "repo": repo_root,
        "session_id": _session_id(),
    }
    if model:
        entry["model"] = model
    line = json.dumps(entry) + "\n"

    # 1. Runtime state directory (~/.pi/agent/state/outside-agent-runs.jsonl)
    try:
        rt_log = runtime_dir() / "state" / "outside-agent-runs.jsonl"
        rt_log.parent.mkdir(parents=True, exist_ok=True)
        with open(rt_log, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass

    # 2. Local repository telemetry if present
    try:
        active_repo = Path(repo_root or cwd or Path.cwd()).resolve()
        repo_telemetry = active_repo / "docs" / "telemetry"
        if repo_telemetry.is_dir():
            with open(repo_telemetry / "outside-agent-runs.jsonl", "a", encoding="utf-8") as f:
                f.write(line)
    except OSError:
        pass


def _log_attempt(
    name: str,
    purpose: str,
    caller_family: str,
    result: str,
    duration_ms: int,
    reason: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
) -> None:
    """Record one attempt (any result) in the runtime state log. Never raises."""
    entry: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "attempt": True,
        "agent": name,
        "family": model_family(model) if model else KINDS[name].family,
        "purpose": purpose,
        "caller_family": caller_family,
        "result": result,
        "duration_ms": duration_ms,
        "repo": _repo_root(cwd),
        "session_id": _session_id(),
    }
    if reason:
        entry["reason"] = reason
    if model:
        entry["model"] = model
    try:
        log = runtime_dir() / "state" / "outside-agent-runs.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def cmd_run(a: argparse.Namespace) -> int:
    if getattr(a, "rubric", False) and a.purpose != "review":
        _say("--rubric is only supported when --purpose is review")
        return 2
    if a.cwd and not os.path.isdir(a.cwd):
        _say(f"--cwd {a.cwd} is not a directory")
        return 2
    if a.effort and not a.model:
        _say("--effort needs --model")
        return 2
    tier = getattr(a, "tier", None)
    if tier and a.model:
        _say("--tier cannot be used with --model")
        return 2
    if a.model is not None and not MODEL_RE.match(a.model):
        _say(f"--model {a.model!r}: use a name from `agy models` (a-z, 0-9, '.', '-')")
        return 2
    a.timeout = resolve_timeout(a.timeout, a.purpose)
    try:
        conf = read_conf()
    except ConfError as e:
        _say(str(e))
        return 2
    if getattr(a, "agent", None):
        target = resolve_agent(a.agent)
        if target not in KINDS:
            _say(f"--agent {a.agent} is unknown; known: {' '.join(KINDS.keys())}")
            return 2
        if target not in conf and KINDS[target].runner != "kiro-acp":
            _say(f"--agent {target} is not enabled in {conf_path()}")
            return 2
        conf = [target]
    runner = getattr(a, "runner", None)
    family_raw = getattr(a, "family", None)
    family = FAMILY_ALIASES[family_raw] if family_raw else None
    if runner:
        if runner == "kiro-acp":
            pool = [k for k in KINDS if KINDS[k].runner == "kiro-acp"]
        else:
            pool = [c for c in conf if KINDS[c].runner == runner]
        if not pool:
            _say(f"--runner {runner} has no enabled candidates in {conf_path()}")
            return 2
        conf = pool
    if family:
        pool = [c for c in conf if KINDS[c].family == family]
        if not pool:
            _say(f"--family {family_raw} has no matching candidates")
            return 2
        conf = pool
    if a.model and not getattr(a, "agent", None) and not runner:
        # Backward compatibility: bare --model without --runner/--agent targets agy.
        if "agy:gemini" not in conf:
            _say(f"--model needs agy:gemini in {conf_path()} (or pass --runner)")
            return 2
        conf = ["agy:gemini"]
    model = a.model
    if not model:
        try:
            load_models()
        except ModelsError as e:
            _say(str(e))
            return 2
    state = load_state()
    now = _now()
    order, skipped = order_candidates(conf, state, now, a.purpose, a.from_)
    notes = [f"{n}({why})" for n, why in skipped]
    if not order:
        reset = _earliest_reset(state, now) or "n/a"
        _say(f"no candidate available; skipped={','.join(notes)}; earliest reset {reset}")
        return 2
    bad = exec_flag_error(a)
    if bad:
        _say(bad)
        return 2
    prompt = apply_rubric(a.prompt) if getattr(a, "rubric", False) else a.prompt
    env = dict(os.environ)
    limited: set[str] = set()
    for name in order:
        if KINDS[name].group in limited:
            notes.append(f"{name}(rate_limit, shared quota)")
            _log_attempt(
                name,
                a.purpose,
                a.from_,
                "skipped",
                0,
                "shared quota rate limited",
                cwd=a.cwd,
                model=model,
            )
            continue
        resolved_model = model or model_for(name, a.purpose, tier)
        if resolved_model is None:
            no_model = f"no model in table for {tier or a.purpose}"
            notes.append(f"{name}({no_model})")
            _log_attempt(name, a.purpose, a.from_, "skipped", 0, no_model, cwd=a.cwd)
            continue
        why = precheck(name, env, purpose=a.purpose, allow_edits=a.allow_edits, allow_exec=getattr(a, "allow_exec", False), cwd=a.cwd)
        if why:
            notes.append(f"{name}(precheck: {why})")
            _log_attempt(name, a.purpose, a.from_, "skipped", 0, why, cwd=a.cwd, model=resolved_model)
            continue
        started = time.monotonic()
        try:
            cls, out = run_one(
                name, prompt, a.purpose, a.allow_edits, a.timeout, a.cwd, model, a.effort,
                getattr(a, "allow_exec", False), tier,
            )
        except BaseException:
            _log_attempt(
                name,
                a.purpose,
                a.from_,
                "interrupted",
                int((time.monotonic() - started) * 1000),
                cwd=a.cwd,
                model=resolved_model,
            )
            raise
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if KINDS[name].runner == "kiro-cli":
            _spawn_kiro_langfuse_sync()
        result = {
            "ok": "ok",
            "transient": "timeout",
            "error": "empty" if not out.strip() else "error",
        }.get(cls, cls)
        _log_attempt(
            name,
            a.purpose,
            a.from_,
            result,
            elapsed_ms,
            error_reason(out) if result == "error" else None,
            cwd=a.cwd,
            model=resolved_model,
        )
        if cls == "ok":
            print(out)
            fresh = load_state()
            fresh["auth"].pop(name, None)
            fresh["last_used"][name] = _now().astimezone(UTC).isoformat()
            save_state(fresh)
            used = (
                f"used={name}{f' tier={tier}' if tier else ''}{f' model={model}' if model else ''} skipped={','.join(notes) or '-'}"
            )
            # Owner decision 2026-10-20: a fresh context makes a reviewer independent,
            # whatever its model family.
            _log_outside_run(
                name=name,
                family=model_family(model) if model else KINDS[name].family,
                purpose=a.purpose,
                caller_family=a.from_,
                exit_code=0,
                independent=True,
                cwd=a.cwd,
                model=resolved_model,
            )
            _say(used)
            return 0
        notes.append(
            f"{name}(timeout after {a.timeout}s)" if cls == "transient" else f"{name}({cls})"
        )
        if cls == "rate_limit":
            record(state, name, cls, rate_limit_reset(KINDS[name].group, now, out))
            limited.add(KINDS[name].group)
            save_state(state)
        elif cls == "auth":
            record(state, name, cls, now + AUTH_DEMOTE)
            save_state(state)
        elif cls == "error":
            if TOOL_DENIAL_RE.search(out):
                _say(f"{name} tool permission denied, trying next candidate:\n{out.strip()}")
                continue
            if not out.strip():
                _say(f"{name} returned no output, stopping")
            else:
                _say(f"{name} failed with an unclassified error, stopping:\n{out}")
            return 2
    earliest = _earliest_reset(state, now)
    tail = f"; earliest reset {earliest}" if earliest else ""
    _say(f"no candidate succeeded; tried={','.join(notes)}{tail}")
    return 2


def _probe_cwd() -> str:
    d = runtime_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return tempfile.gettempdir()
    return str(d)


def _probe(name: str, cwd: str) -> tuple[str, str]:
    why = precheck(name, dict(os.environ))
    if why:
        return name, why
    try:
        if model_for(name, "review") is None:
            return name, "no model in table"
    except ModelsError as e:
        return name, str(e).splitlines()[0][:200]
    cls, out = run_one(name, "Reply with exactly: OK", "review", False, 60, cwd)
    return name, ("ok" if cls == "ok" else (out.splitlines() or [cls])[-1][:60])


def cmd_init(a: argparse.Namespace) -> int:
    from concurrent.futures import ThreadPoolExecutor

    # A repo's agent Stop hooks (e.g. a harness gate) would run after every probe answer.
    cwd = _probe_cwd()
    try:
        with ThreadPoolExecutor(max_workers=len(DEFAULT_ORDER)) as ex:
            results = dict(ex.map(lambda n: _probe(n, cwd), DEFAULT_ORDER))
    except Exception as e:  # install must not fail on detection
        _say(f"WARNING: detection failed: {e}", sys.stdout)
        results = {}
    live = [n for n in DEFAULT_ORDER if results.get(n) == "ok"]
    failed = [(n, results.get(n, "not probed")) for n in DEFAULT_ORDER if n not in live]
    if conf_path().exists() and not a.force:
        try:
            listed = read_conf()
        except ConfError as e:
            _say(f"WARNING: {e}", sys.stdout)
            return 0
        add = [n for n in live if n not in listed]
        gone = [n for n in listed if n not in live]
        if add or gone:
            _say(
                f"detected but not listed: {' '.join(add) or '-'}; "
                f"listed but not found: {' '.join(gone) or '-'}",
                sys.stdout,
            )
        else:
            _say("conf matches detection", sys.stdout)
        return 0
    try:
        write_conf(live, failed, _now().strftime("%Y-%m-%d"))
    except OSError as e:
        _say(f"WARNING: could not write {conf_path()}: {e}", sys.stdout)
        return 0
    _say(f"wrote {conf_path()}: {' '.join(live) or '(none)'}", sys.stdout)
    return 0


_KIRO_MODEL_LINE = re.compile(r"^(?:\* | {2})?([A-Za-z0-9][\w.:-]*)\s+\d+(?:\.\d+)?x credits")


def parse_kiro_models(text: str) -> set[str]:
    return {m.group(1) for m in map(_KIRO_MODEL_LINE.match, text.splitlines()) if m}


def kiro_table_problems(table: dict[str, dict[str, str]], listed: set[str]) -> list[str]:
    return [
        f"{agent}.{tier} = {model} is not listed by kiro-cli"
        for agent in ("kiro-cli:claude", "kiro-cli:gpt", "kiro-gw:claude", "kiro-gw:gpt")
        for tier, model in table.get(agent, {}).items()
        if model not in listed
    ]


def _kiro_models_status(table: dict[str, dict[str, str]]) -> list[str]:
    if not shutil.which("kiro-cli"):
        return ["models: SKIP (kiro-cli not on PATH)"]
    try:
        r = subprocess.run(
            ["kiro-cli", "chat", "--list-models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return ["models: SKIP (kiro-cli list failed)"]
    listed = parse_kiro_models(r.stdout) if r.returncode == 0 else set()
    if not listed:
        return ["models: SKIP (kiro-cli list failed)"]
    return [f"models: {p}" for p in kiro_table_problems(table, listed)] or ["models: ok"]


def cmd_status(a: argparse.Namespace) -> int:
    now = _now()
    listed: list[str] | None = None
    try:
        listed = read_conf()
        print("conf: " + " ".join(listed))
    except ConfError as e:
        print(f"conf: {e}")
    st = load_state()
    for g, v in st["groups"].items():
        u = _active(v, now)
        if u:
            print(f"{g}: rate_limit until {u:%Y-%m-%d %H:%M}")
    for n, v in st["auth"].items():
        u = _active(v, now)
        if u:
            print(f"{n}: auth failure, demoted until {u:%Y-%m-%d %H:%M}")
    if listed is not None and not any(KINDS[n].runner.startswith("kiro") for n in listed):
        return 0
    try:
        lines = _kiro_models_status(load_models())
    except ModelsError as e:
        lines = [f"models: {str(e).splitlines()[0]}"]
    print("\n".join(lines))
    return 0


def cmd_reset(a: argparse.Namespace) -> int:
    target = resolve_agent(a.target) if a.target else None
    if target and target not in KINDS and target not in {k.group for k in KINDS.values()}:
        groups = " ".join(sorted({k.group for k in KINDS.values()}))
        _say(f"unknown target '{a.target}'; known: {' '.join(KINDS)} or a group ({groups})")
        return 2
    st = load_state()
    if target:
        st["groups"].pop(target, None)
        st["auth"].pop(target, None)
        if target in KINDS:
            st["groups"].pop(KINDS[target].group, None)
    else:
        st = {"groups": {}, "auth": {}}
    save_state(st)
    return 0


def cmd_allow_agy(a: argparse.Namespace) -> int:
    f = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    if not f.parent.is_dir():
        _say("agy settings dir not found, skipped", sys.stdout)
        return 0
    try:
        d = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        allow = d.setdefault("permissions", {}).setdefault("allow", [])
        if not isinstance(allow, list):
            raise TypeError("permissions.allow is not a list")
    except (OSError, ValueError, TypeError, AttributeError) as e:
        _say(f"{f} left unchanged, cannot read it: {e}")
        return 2
    removed = [
        r
        for r in allow
        if isinstance(r, str)
        and r not in AGY_REVIEW_ALLOW
        and (r in AGY_REVIEW_RETIRED or r.startswith(_AGY_REVIEW_OLD_REGEX))
    ]
    added = [r for r in AGY_REVIEW_ALLOW if r not in allow]
    if added or removed:
        allow[:] = [r for r in allow if r not in removed] + added
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
        if f.exists():
            tmp.chmod(f.stat().st_mode & 0o777)
        os.replace(tmp, f)
    _say(
        f"agy review allowlist: {len(added)} rule(s) added, {len(removed)} rule(s) removed",
        sys.stdout,
    )
    return 0


def cmd_sandbox_profile(a: argparse.Namespace) -> int:
    """Print the sandbox-exec profile for the git repos containing --cwd (used by the Pi subagent extension)."""
    if not sandbox_available():
        _say("sandbox-exec is not available on this host")
        return 3
    chain = _repo_chain(a.cwd)
    if not chain:
        _say(f"{a.cwd or os.getcwd()} is not inside a git repository")
        return 3
    try:
        argv = sandbox_wrap(["true"], Path(chain[0]), chain)
    except ValueError as e:
        _say(str(e))
        return 3
    if getattr(a, "print_root", False):
        sys.stdout.write("\n".join(os.path.realpath(r) for r in chain))
    else:
        sys.stdout.write(argv[2])
    return 0


def _positive_int(s: str) -> int:
    try:
        n = int(s)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be an integer >= 1, got {s!r}")
    return n


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        _say(message)
        sys.exit(2)


def main(argv: list[str]) -> int:
    p = _Parser(prog="outside-agent.sh")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_Parser)
    r = sub.add_parser("run")
    r.add_argument("--purpose", choices=("delegate", "review", "investigate"), required=True)
    r.add_argument("--from", dest="from_", choices=FAMILIES, required=True)
    r.add_argument(
        "--timeout",
        type=_positive_int,
        default=None,
        help=f"seconds per agent (default and minimum {MIN_TIMEOUT})",
    )
    r.add_argument("--cwd")
    r.add_argument("--allow-edits", action="store_true")
    r.add_argument(
        "--allow-exec",
        action="store_true",
        help="review only: let the reviewer run commands; the repo is write-protected by an OS sandbox (macOS)",
    )
    r.add_argument(
        "--runner",
        choices=RUNNERS,
        help="filter by runner/transport (kiro-cli, kiro-gw, kiro-acp, agy, direct)",
    )
    r.add_argument(
        "--family",
        choices=FAMILY_CHOICES,
        help="filter by model family (claude, gpt/openai, gemini)",
    )
    r.add_argument(
        "--agent",
        choices=tuple(KINDS.keys()) + tuple(AGENT_ALIASES.keys()),
        help="run a specific agent (e.g. kiro-cli:claude, kiro-gw:gpt, or legacy alias)",
    )
    r.add_argument(
        "--tier",
        choices=TIERS,
        help="model tier override (better | normal); defaults by purpose (review/investigate=better, delegate=normal)",
    )
    r.add_argument("--model", help="explicit model ID (defaults to agy:gemini if --runner omitted)")
    r.add_argument("--effort", choices=EFFORTS, help="effort level; needs --model")
    r.add_argument(
        "--rubric",
        action="store_true",
        help="Append multidimensional evaluator rubric to review prompt",
    )
    r.add_argument("prompt")
    i = sub.add_parser("init")
    i.add_argument("--force", action="store_true")
    sub.add_parser("status")
    s = sub.add_parser("reset")
    s.add_argument("target", nargs="?")
    sub.add_parser("allow-agy")
    sp = sub.add_parser("sandbox-profile")
    sp.add_argument("--cwd")
    sp.add_argument("--print-root", action="store_true", help="print the repo root that would be protected")
    a = p.parse_args(argv)
    return {
        "run": cmd_run,
        "init": cmd_init,
        "status": cmd_status,
        "reset": cmd_reset,
        "allow-agy": cmd_allow_agy,
        "sandbox-profile": cmd_sandbox_profile,
    }[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
