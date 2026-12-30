"""Host-local configuration, independent of detected capabilities."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

import agentfs

warning = ""


def path():
    return agentfs.agent_dir() / "host-local.json"


def load(config_path=None) -> dict:
    global warning
    warning = ""
    try:
        value = json.loads((config_path or path()).read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("expected an object")
        return value
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        warning = f"{config_path or path()}: {exc}"
        return {}


def save(update_fn, config_path=None, default_mode=None):
    target = config_path or path()
    if target.is_symlink():
        if not target.exists():
            raise OSError(f"Refusing to write through dangling symlink: {target}")
        target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target.with_name(target.name + '.lock'), 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = load(target)
        if warning and target.exists():
            raise ValueError(f"refusing to overwrite unreadable {warning}")
        update_fn(value)
        agentfs.atomic_write_text(target, json.dumps(value, indent=2) + "\n", mode=None if target.exists() else default_mode)


def allowed_harness(name: str) -> bool:
    harnesses = load().get("harnesses")
    return not isinstance(harnesses, dict) or harnesses.get(name) is not False


def outside_agents() -> list | None:
    value = load()
    if "outsideAgents" not in value:
        return None
    return value["outsideAgents"]


def kiro_mode(agent_dir: Path | None = None) -> str:
    gateway = load(agent_dir / 'host-local.json' if agent_dir is not None else None).get("kiroGateway")
    mode = gateway.get("mode") if isinstance(gateway, dict) else None
    if mode in ("none", "local"):
        return mode
    state = Path(os.environ.get('KIRO_GATEWAY_STATE_FILE') or (agent_dir or agentfs.agent_dir()) / 'kiro-gateway.state')
    return "local" if state.exists() else "none"
