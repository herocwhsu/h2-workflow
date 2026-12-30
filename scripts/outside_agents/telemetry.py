from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from outside_agent_sandbox import _repo_root

from .catalog import KINDS, MULTI_FAMILY_AGENTS, model_family
from .common import UTC
from .state import runtime_dir

def _session_id() -> str | None:
    """Claude Code's session, so run records can tell this session's rows from a parallel one's."""
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def _spawn_kiro_langfuse_sync() -> None:
    """Fire-and-forget Langfuse sync + 30-day recycling for kiro-cli sessions. Never raises."""
    if os.environ.get("LANGFUSE_DISABLE") == "1":
        return
    sync_script = Path(__file__).resolve().parents[1] / "sync-cli-sessions.py"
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
    model_source: str | None = None,
    same_family: str | None = None,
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
    if same_family is not None:
        entry["same_family"] = same_family
    if model:
        entry["model"] = model
    if model_source:
        entry['model_source'] = model_source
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
    model_source: str | None = None,
) -> None:
    """Record one attempt (any result) in the runtime state log. Never raises."""
    fam = model_family(model) if model else "unknown"
    resolved_fam = fam if fam != "unknown" else ("unknown" if name in MULTI_FAMILY_AGENTS else KINDS[name].family)
    entry: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "attempt": True,
        "agent": name,
        "family": resolved_fam,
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
    if model_source:
        entry['model_source'] = model_source
    try:
        log = runtime_dir() / "state" / "outside-agent-runs.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass
