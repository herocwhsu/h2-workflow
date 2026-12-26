from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import NamedTuple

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


MIN_TIMEOUT = 1200
REVIEW_TIMEOUT = 1200
DELEGATE_TIMEOUT = 1200


def default_timeout(purpose: str) -> int:
    """All outside-agent runs use at least 1200s to avoid premature timeouts."""
    return REVIEW_TIMEOUT if purpose in ("review", "investigate") else DELEGATE_TIMEOUT


def resolve_timeout(timeout: int | None, purpose: str) -> int:
    return max(MIN_TIMEOUT, timeout if timeout is not None else default_timeout(purpose))


# agy serves other families too (agy models, 1.4.11): the family follows the model name.
MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,63}$")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def model_family(model: str) -> str:
    provider, sep, model_id = (model or "").lower().rpartition("/")
    if not sep:
        provider = ""
    if re.search(r"claude|opus|sonnet|haiku", model_id):
        return "claude"
    if re.search(r"gemini", model_id):
        return "gemini"
    if re.search(r"gpt|codex|(^|[/-])o\d", model_id):
        return "openai"
    if re.search(r"claude|anthropic", provider):
        return "claude"
    if re.search(r"gemini|google|antigravity|agy", provider):
        return "gemini"
    if re.search(r"gpt|openai|codex", provider):
        return "openai"
    return "unknown"


TIERS = ("better", "normal")
TIER_BY_PURPOSE = {"investigate": "better", "review": "better", "delegate": "normal"}


class ModelsError(Exception):
    pass


def models_path() -> Path:
    override = os.environ.get("OUTSIDE_AGENT_MODELS")
    return Path(override) if override else Path(__file__).resolve().parents[2] / "catalog.json"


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
