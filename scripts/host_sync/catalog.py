"""Canonical model, provider, and pricing catalog loader for h2-workflow."""

from __future__ import annotations

import json
import pathlib
import platform
import re
import shlex
import shutil
from typing import Any, Optional

import agentfs

_EFFORT_SUFFIXES = tuple(
    sorted(
        {
            "-l", "-m", "-h", "-xh", "-low", "-medium", "-high", "-xhigh",
            "-minimal", "-max", "-thinking", "-preview", "-latest",
            ":low", ":medium", ":high", ":xhigh", ":minimal", ":max",
            ":thinking", ":preview", ":latest",
        },
        key=len,
        reverse=True,
    )
)


def _strip_effort_suffixes(model_base: str) -> str:
    while True:
        matched = False
        for suffix in _EFFORT_SUFFIXES:
            if model_base.endswith(suffix):
                model_base = model_base[: -len(suffix)]
                matched = True
                break
        if not matched:
            return model_base
_DEFAULT_CATALOG_PATH = pathlib.Path(__file__).resolve().parent.parent.parent / "catalog.json"
_CATALOG_CACHE: dict[pathlib.Path, tuple[int, dict[str, Any]]] = {}


def load_catalog(catalog_path: Optional[pathlib.Path] = None) -> dict[str, Any]:
    path = (catalog_path or _DEFAULT_CATALOG_PATH).resolve()
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return {}
    cached = _CATALOG_CACHE.get(path)
    if cached and cached[0] == mtime_ns:
        return cached[1]
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    _CATALOG_CACHE[path] = (mtime_ns, parsed)
    return parsed


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_write: int = 0,
    catalog_path: Optional[pathlib.Path] = None,
) -> float:
    """Estimate USD cost using pricing rules from h2-workflow/catalog.json."""
    in_tok = max(0, int(input_tokens or 0))
    out_tok = max(0, int(output_tokens or 0))
    cr_tok = max(0, int(cache_read or 0))
    cw_tok = max(0, int(cache_write or 0))
    if in_tok == 0 and out_tok == 0 and cr_tok == 0 and cw_tok == 0:
        return 0.0

    catalog = load_catalog(catalog_path)
    rules = catalog.get("pricing") or []
    m = (model or "").lower()
    base = _strip_effort_suffixes(m.rsplit("/", 1)[-1])

    for rule in rules:
        if not isinstance(rule, dict):
            continue
        pattern = str(rule.get("match") or "")
        match_type = rule.get("matchType") or "substring"
        matched = False
        if match_type == "substring":
            matched = any(tok and tok in m for tok in pattern.lower().split("|"))
        elif match_type == "baseRegex":
            try:
                matched = bool(re.match(pattern, base, re.IGNORECASE))
            except re.error:
                continue
        if matched:
            try:
                cost = (
                    in_tok * float(rule.get("input", 0.0))
                    + out_tok * float(rule.get("output", 0.0))
                    + cr_tok * float(rule.get("cacheRead", 0.0))
                    + cw_tok * float(rule.get("cacheWrite", 0.0))
                ) / 1_000_000.0
            except (TypeError, ValueError):
                continue
            return round(cost, 8)
    return 0.0


LEGACY_KEY_EXPRS = (
    '!security find-generic-password -s "agent-skills-setup:kiro-gateway" -a "proxy-key" -w',
    "!secret-tool lookup service agent-skills-setup:kiro-gateway username proxy-key",
    "!secret-tool lookup service agent-skills-setup:kiro-gateway account proxy-key",
)


def _agent_dir(agent_dir: Optional[pathlib.Path]) -> pathlib.Path:
    if agent_dir is not None:
        return pathlib.Path(agent_dir)
    return agentfs.agent_dir()


def _agent_cred_expr(agent_dir: pathlib.Path) -> str:
    return "!" + shlex.quote(f"{agent_dir}/bin/agent-cred") + " get kiro-gateway proxy-key"


def detect_key_expr(mode: str = "auto", agent_dir: Optional[pathlib.Path] = None) -> str:
    base = _agent_dir(agent_dir)
    resolved_mode = mode
    if resolved_mode == "auto":
        if platform.system() == "Darwin" and shutil.which("security"):
            resolved_mode = "keychain"
        elif shutil.which("secret-tool"):
            resolved_mode = "secret-tool"
        elif (base / "credentials.json").is_file():
            resolved_mode = "keychain"
        else:
            resolved_mode = "env"

    if resolved_mode in ("keychain", "secret-tool"):
        return _agent_cred_expr(base)
    if resolved_mode == "env":
        return "$KIRO_PROXY_KEY"
    raise ValueError(f"Invalid key_mode: {mode} (expected auto|keychain|secret-tool|env)")


def get_outside_agent_models(catalog_path: Optional[pathlib.Path] = None) -> dict[str, dict[str, str]]:
    catalog = load_catalog(catalog_path)
    raw = catalog.get("outsideAgents")
    return raw if isinstance(raw, dict) else {}


def get_provider_configs(catalog_path: Optional[pathlib.Path] = None) -> dict[str, Any]:
    catalog = load_catalog(catalog_path)
    raw = catalog.get("providers")
    return raw if isinstance(raw, dict) else {}
