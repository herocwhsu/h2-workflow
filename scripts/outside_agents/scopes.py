"""Strict per-repository authorization scopes for outside-agent.sh (fail-closed)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path

import agentfs
from outside_agent_sandbox import _git, _git_path

from .catalog import KINDS

SCOPES_KEY = "outsideAgentScopes"
ALLOWED_ENTRY_KEYS = frozenset({"repo", "agents", "allow"})
VALID_ALLOW = ("review", "review-exec", "investigate", "delegate", "delegate-edits")
DEFAULT_ALLOW = ("review",)


@dataclass(frozen=True)
class ScopeRule:
    repo: str
    repo_key: str
    top: str | None
    git_common_dir: str | None
    agents: tuple[str, ...]
    allow: tuple[str, ...]


@dataclass(frozen=True)
class LoadedScopes:
    configured: bool
    rules: tuple[ScopeRule, ...]
    error: str | None
    warnings: tuple[str, ...]
    detail: str | None = None


@dataclass(frozen=True)
class ScopeEvaluation:
    configured: bool
    matched: bool
    agents: tuple[str, ...]
    allow: tuple[str, ...]
    error: str | None


def required_capability(purpose: str, allow_edits: bool, allow_exec: bool) -> str:
    if purpose == "review":
        return "review-exec" if allow_exec else "review"
    if purpose == "investigate":
        return "investigate"
    if purpose == "delegate":
        return "delegate-edits" if allow_edits else "delegate"
    raise ValueError(f"unsupported purpose: {purpose!r}")


def _valid_path_str(value: object) -> bool:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _git_repo_identity(target: str) -> tuple[str, str] | None:
    """Return (realpath_toplevel, realpath_git_common_dir) for a non-bare git worktree, ignoring ambient GIT_*."""
    if not _valid_path_str(target):
        return None
    try:
        if not os.path.isdir(target):
            return None
        real_dir = os.path.realpath(target)
    except (OSError, ValueError, UnicodeError):
        return None
    top = _git(real_dir, "rev-parse", "--show-toplevel", timeout=10)
    if top is None or top.returncode != 0 or not top.stdout.strip():
        return None
    common = _git(real_dir, "rev-parse", "--git-common-dir", timeout=10)
    if common is None or common.returncode != 0 or not common.stdout.strip():
        return None
    raw_top = _git_path(top.stdout)
    top_path = Path(raw_top) if os.path.isabs(raw_top) else Path(real_dir) / raw_top
    raw_common = _git_path(common.stdout)
    common_path = Path(raw_common) if os.path.isabs(raw_common) else Path(real_dir) / raw_common
    try:
        real_top = os.path.realpath(top_path)
        real_common = os.path.realpath(common_path)
    except (OSError, ValueError, UnicodeError):
        return None
    if real_dir != real_top and not real_dir.startswith(real_top + os.sep):
        return None
    return real_top, real_common


def _registered_worktrees(rule_root: str) -> frozenset[str]:
    """Canonical roots of all registered git worktrees for rule_root (rejects forged .git pointers)."""
    r = _git(rule_root, "worktree", "list", "--porcelain", "-z", timeout=10)
    if r is None or r.returncode != 0:
        return frozenset()
    roots: list[str] = []
    for token in r.stdout.split("\x00"):
        if token.startswith("worktree "):
            wt = token[len("worktree "):]
            if _valid_path_str(wt):
                try:
                    roots.append(os.path.realpath(wt))
                except (OSError, ValueError, UnicodeError):
                    pass
    return frozenset(roots)


def _git_common_dir(target: str) -> str | None:
    """Canonical realpath of git-common-dir for a non-bare git worktree, ignoring ambient GIT_*."""
    ident = _git_repo_identity(target)
    return ident[1] if ident is not None else None


def load_scopes(agent_dir: Path | None = None) -> LoadedScopes:
    """Strictly load and validate outsideAgentScopes from host-local.json (never fails open)."""
    cfg_path = (agent_dir or agentfs.agent_dir()) / "host-local.json"
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return LoadedScopes(
            configured=False,
            rules=(),
            error=f"{SCOPES_KEY} is not configured ({cfg_path} not found)",
            warnings=(),
        )
    except (OSError, UnicodeError) as exc:
        return LoadedScopes(
            configured=False,
            rules=(),
            error=f"cannot read host-local.json ({cfg_path}): {exc}",
            warnings=(),
        )

    try:
        data = json.loads(raw_text)
    except (ValueError, RecursionError) as exc:
        return LoadedScopes(
            configured=False,
            rules=(),
            error=f"invalid JSON in host-local.json ({cfg_path})",
            warnings=(),
            detail=f"invalid JSON in host-local.json ({cfg_path}): {exc}",
        )

    if not isinstance(data, dict):
        return LoadedScopes(
            configured=False,
            rules=(),
            error=f"invalid host-local.json ({cfg_path}): expected a JSON object",
            warnings=(),
        )

    if SCOPES_KEY not in data:
        return LoadedScopes(
            configured=False,
            rules=(),
            error=f"{SCOPES_KEY} is not configured in {cfg_path}",
            warnings=(),
        )

    raw_scopes = data[SCOPES_KEY]
    if not isinstance(raw_scopes, list):
        return LoadedScopes(
            configured=True,
            rules=(),
            error=f"{SCOPES_KEY} must be a list of scope objects",
            warnings=(),
        )

    rules: list[ScopeRule] = []
    warnings: list[str] = []
    seen_repos: dict[str, int] = {}

    for idx, entry in enumerate(raw_scopes):
        label = f"{SCOPES_KEY}[{idx}]"
        if not isinstance(entry, dict):
            return LoadedScopes(configured=True, rules=(), error=f"{label} must be an object", warnings=())

        unknown_keys = sorted(set(entry.keys()) - ALLOWED_ENTRY_KEYS)
        if unknown_keys:
            return LoadedScopes(
                configured=True,
                rules=(),
                error=f"{label} has unknown key(s)",
                warnings=(),
                detail=f"{label} has unknown key(s): {', '.join(unknown_keys)}",
            )

        repo = entry.get("repo")
        if not _valid_path_str(repo) or not os.path.isabs(repo):
            return LoadedScopes(
                configured=True,
                rules=(),
                error=f"{label}.repo must be a valid non-empty absolute path",
                warnings=(),
            )

        raw_agents = entry.get("agents")
        if not isinstance(raw_agents, list) or len(raw_agents) == 0:
            return LoadedScopes(
                configured=True,
                rules=(),
                error=f"{label}.agents must be a non-empty list of canonical agent IDs",
                warnings=(),
            )
        agents: list[str] = []
        for item in raw_agents:
            if not isinstance(item, str) or item not in KINDS:
                return LoadedScopes(
                    configured=True,
                    rules=(),
                    error=f"{label}.agents contains an invalid or non-canonical agent",
                    warnings=(),
                    detail=f"{label}.agents contains invalid or non-canonical agent {item!r}",
                )
            if item == "direct:pi":
                return LoadedScopes(
                    configured=True,
                    rules=(),
                    error=f"{label}.agents may not include 'direct:pi' (its provider follows settings.json)",
                    warnings=(),
                )
            if item in agents:
                return LoadedScopes(
                    configured=True,
                    rules=(),
                    error=f"{label}.agents contains duplicate agent {item!r}",
                    warnings=(),
                )
            agents.append(item)

        if "allow" in entry:
            raw_allow = entry["allow"]
            if not isinstance(raw_allow, list) or len(raw_allow) == 0:
                return LoadedScopes(
                    configured=True,
                    rules=(),
                    error=f"{label}.allow must be a non-empty list of capabilities ({', '.join(VALID_ALLOW)})",
                    warnings=(),
                )
            allow: list[str] = []
            for cap in raw_allow:
                if not isinstance(cap, str) or cap not in VALID_ALLOW:
                    return LoadedScopes(
                        configured=True,
                        rules=(),
                        error=f"{label}.allow contains an unknown capability (valid: {', '.join(VALID_ALLOW)})",
                        warnings=(),
                        detail=f"{label}.allow contains unknown capability {cap!r} (valid: {', '.join(VALID_ALLOW)})",
                    )
                if cap in allow:
                    return LoadedScopes(
                        configured=True,
                        rules=(),
                        error=f"{label}.allow contains duplicate capability {cap!r}",
                        warnings=(),
                    )
                allow.append(cap)
            allow_tuple = tuple(allow)
        else:
            allow_tuple = DEFAULT_ALLOW

        try:
            real_repo = os.path.realpath(repo)
        except (OSError, ValueError, UnicodeError):
            return LoadedScopes(
                configured=True,
                rules=(),
                error=f"{label}.repo is not a valid filesystem path",
                warnings=(),
            )
        ident = _git_repo_identity(repo)
        if ident is None:
            top, common = None, None
            warnings.append(f"{label}: repo path {repo!r} does not exist or is not a git repository")
            repo_key = f"path:{os.path.normpath(real_repo)}"
        else:
            top, common = ident
            if real_repo != top:
                return LoadedScopes(
                    configured=True,
                    rules=(),
                    error=f"{label}.repo must be a git repository root, not a subdirectory",
                    warnings=(),
                )
            repo_key = f"git:{common}"

        if repo_key in seen_repos:
            return LoadedScopes(
                configured=True,
                rules=(),
                error=f"{label} duplicates repository of {SCOPES_KEY}[{seen_repos[repo_key]}]",
                warnings=(),
            )
        seen_repos[repo_key] = idx
        rules.append(
            ScopeRule(
                repo=repo,
                repo_key=repo_key,
                top=top,
                git_common_dir=common,
                agents=tuple(agents),
                allow=allow_tuple,
            )
        )

    return LoadedScopes(configured=True, rules=tuple(rules), error=None, warnings=tuple(warnings))


def evaluate_scope(cwd: str | None, agent_dir: Path | None = None) -> ScopeEvaluation:
    """Evaluate outsideAgentScopes for a directory without exposing unrelated repo paths."""
    loaded = load_scopes(agent_dir)
    if loaded.error is not None:
        return ScopeEvaluation(
            configured=loaded.configured,
            matched=False,
            agents=(),
            allow=(),
            error=loaded.error,
        )
    target = cwd if cwd is not None else os.getcwd()
    ident = _git_repo_identity(target)
    if ident is None:
        return ScopeEvaluation(configured=True, matched=False, agents=(), allow=(), error=None)
    target_top, common = ident
    for rule in loaded.rules:
        if rule.git_common_dir == common and rule.top is not None:
            if target_top == rule.top or target_top in _registered_worktrees(rule.top):
                return ScopeEvaluation(
                    configured=True,
                    matched=True,
                    agents=rule.agents,
                    allow=rule.allow,
                    error=None,
                )
    return ScopeEvaluation(configured=True, matched=False, agents=(), allow=(), error=None)


def enforce_run_scope(
    cwd: str | None,
    candidates: list[str],
    purpose: str,
    allow_edits: bool,
    allow_exec: bool,
    agent_dir: Path | None = None,
) -> tuple[list[str], str | None]:
    """Fail closed if cwd, capability, or candidates are not authorized by outsideAgentScopes."""
    ev = evaluate_scope(cwd, agent_dir)
    if ev.error is not None:
        return [], ev.error
    if not ev.matched:
        return [], f"no {SCOPES_KEY} entry matches {cwd or os.getcwd()}"
    cap = required_capability(purpose, allow_edits, allow_exec)
    if cap not in ev.allow:
        return [], f"{SCOPES_KEY} for this repo does not allow '{cap}' (allowed: {', '.join(ev.allow)})"
    allowed = [c for c in candidates if c in ev.agents]
    if not allowed:
        return [], f"no candidate allowed by {SCOPES_KEY} for this repo (allowed agents: {', '.join(ev.agents)})"
    return allowed, None
