"""Host-local configuration, independent of detected capabilities."""
from __future__ import annotations

import json

import agentfs

warning = ""


def path():
    return agentfs.agent_dir() / "host-local.json"


def load() -> dict:
    global warning
    warning = ""
    try:
        value = json.loads(path().read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("expected an object")
        return value
    except (OSError, UnicodeError, ValueError) as exc:
        warning = f"{path()}: {exc}"
        return {}


def save(update_fn):
    value = load()
    if warning and path().exists():
        raise ValueError(f"refusing to overwrite unreadable {warning}")
    update_fn(value)
    agentfs.atomic_write_text(path(), json.dumps(value, indent=2) + "\n")


def allowed_harness(name: str) -> bool:
    harnesses = load().get("harnesses")
    return not isinstance(harnesses, dict) or harnesses.get(name) is not False


def outside_agents() -> list | None:
    value = load()
    if "outsideAgents" not in value:
        return None
    return value["outsideAgents"] if isinstance(value["outsideAgents"], list) else []


def kiro_mode() -> str:
    gateway = load().get("kiroGateway")
    mode = gateway.get("mode") if isinstance(gateway, dict) else None
    if mode in ("none", "local"):
        return mode
    return "local" if (agentfs.agent_dir() / "kiro-gateway.state").exists() else "none"
