"""Incremental sync state persistence, file signatures, and exponential backoff."""

from __future__ import annotations

import fcntl
import json
import math
import pathlib
import re
import time
from typing import Any

import agentfs

def state_path_for_host(agent_dir: pathlib.Path, host: str) -> pathlib.Path:
    norm = host.strip().rstrip("/").lower()
    if norm in ("http://localhost:3000", "http://127.0.0.1:3000"):
        return agent_dir / "cli-sync-state.json"
    slug = re.sub(r"[^a-z0-9.-]+", "-", norm.split("://", 1)[-1]).strip("-")[:48] or "remote"
    return agent_dir / f"cli-sync-state.{slug}.json"


def file_signature(path: pathlib.Path) -> list[int]:
    st = path.stat()
    sig = [st.st_mtime_ns, st.st_size]
    wal = path.with_name(path.name + "-wal")
    try:
        wst = wal.stat()
    except FileNotFoundError:
        wst = None
    if wst is not None and wst.st_size > 0:
        # SQLite rewrites a WAL in place after a checkpoint, so size alone can stay flat.
        # An empty WAL's mtime is ignored: agy touches it on every open.
        sig.extend([wst.st_mtime_ns, wst.st_size])
    sub_dir = path.parent / path.stem / "subagents"
    if sub_dir.is_dir():
        sub_files = sorted(sub_dir.glob("agent-*.jsonl"))
        sig.append(len(sub_files))
        sig.append(max((f.stat().st_mtime_ns for f in sub_files), default=0))
    return sig


_file_signature = file_signature


def get_file_entry(path: pathlib.Path, state: dict[str, Any]) -> tuple[list[int] | None, dict[str, str]]:
    entry = state.get(str(path))
    if isinstance(entry, list):
        return entry, {}
    if isinstance(entry, dict):
        sig = entry.get("sig") if isinstance(entry.get("sig"), list) else None
        raw_sent = entry.get("sent")
        sent = {str(k): str(v) for k, v in raw_sent.items()} if isinstance(raw_sent, dict) else {}
        return sig, sent
    return None, {}


def get_sent_hashes(path: pathlib.Path, state: dict[str, Any]) -> dict[str, str]:
    _, sent = get_file_entry(path, state)
    return dict(sent)


def needs_sync(path: pathlib.Path, state: dict[str, Any]) -> bool:
    if not path.is_file():
        return False
    sig, _ = get_file_entry(path, state)
    return sig != _file_signature(path)


def mark_synced(
    path: pathlib.Path,
    state: dict[str, Any],
    sent_hashes: dict[str, str] | None = None,
    sig: list[int] | None = None,
) -> None:
    if path.is_file() or sig is not None:
        _, prev_sent = get_file_entry(path, state)
        sent = dict(prev_sent if sent_hashes is None else sent_hashes)
        recorded_sig = list(sig) if sig is not None else file_signature(path)
        state[str(path)] = {"sig": recorded_sig, "sent": sent}


def mark_partial(path: pathlib.Path, state: dict[str, Any], sent_hashes: dict[str, str]) -> None:
    prev_sig, _ = get_file_entry(path, state)
    # Clear sig if it already matches the file on disk (e.g. partial failure during --force) so retry runs.
    cur_sig = _file_signature(path) if path.is_file() else None
    keep_sig = list(prev_sig) if prev_sig is not None and prev_sig != cur_sig else []
    state[str(path)] = {"sig": keep_sig, "sent": dict(sent_hashes)}


BACKOFF_BASE_SECS = 3600
BACKOFF_MAX_SECS = 86400


def backoff_delay_secs(consecutive_failures: int) -> int:
    """Exponential backoff in seconds: 1h, 2h, 4h, 8h, 16h, capped at 24h."""
    return min(BACKOFF_BASE_SECS * (2 ** max(consecutive_failures - 1, 0)), BACKOFF_MAX_SECS)


def is_backoff_active(state: dict[str, Any], now: float | None = None) -> tuple[bool, float]:
    entry = state.get("_backoff")
    if not isinstance(entry, dict):
        return False, 0.0
    next_retry = entry.get("next_retry_at")
    if not isinstance(next_retry, (int, float)) or not math.isfinite(next_retry):
        return False, 0.0
    cur = time.time() if now is None else now
    remaining = float(next_retry) - cur
    # Guard against clock jumps that could otherwise lock out retries for > 24h.
    if remaining <= 0 or remaining > BACKOFF_MAX_SECS:
        return False, 0.0
    return True, remaining


def next_backoff_entry(state: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    prev = state.get("_backoff")
    failures = 0
    if isinstance(prev, dict):
        try:
            failures = max(0, int(prev.get("consecutive_failures", 0)))
        except (TypeError, ValueError):
            failures = 0
    failures += 1
    cur = time.time() if now is None else now
    delay = backoff_delay_secs(failures)
    return {
        "consecutive_failures": failures,
        "delay_secs": delay,
        "next_retry_at": cur + delay,
    }


def save_state(
    state_path: pathlib.Path,
    updates: dict[str, Any],
    deletes: set[str] | None = None,
    prune_missing: bool = False,
    clear_backoff_matching: float | None = None,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with open(state_path.with_name(state_path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current: dict[str, Any] = {}
        if state_path.is_file():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, dict):
                current = loaded
        if prune_missing:
            for k in list(current.keys()):
                if not k.startswith("_") and not pathlib.Path(k).exists():
                    current.pop(k, None)
        if clear_backoff_matching is not None:
            b = current.get("_backoff")
            if isinstance(b, dict):
                nr = b.get("next_retry_at")
                if not isinstance(nr, (int, float)) or nr == clear_backoff_matching or nr <= time.time():
                    current.pop("_backoff", None)
        for k in deletes or ():
            current.pop(k, None)
        current.update(updates)
        agentfs.atomic_write_text(state_path, json.dumps(current, indent=2) + "\n")


