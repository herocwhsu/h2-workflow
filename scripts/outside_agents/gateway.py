from __future__ import annotations

import json
import os
from pathlib import Path

import credstore

STRIP_ENV = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
)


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
    try:
        return credstore.get("kiro-gateway", "proxy-key") or ""
    except credstore.CredError:
        return ""


def _agy_trusted(cwd: str | None) -> bool:
    try:
        d = json.loads((Path.home() / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
        trusted = [os.path.realpath(p) for p in d.get("trustedWorkspaces", []) if isinstance(p, str)]
    except (OSError, ValueError, AttributeError):
        return False
    here = os.path.realpath(cwd or os.getcwd())
    return any(here == t or here.startswith(t + os.sep) for t in trusted)
