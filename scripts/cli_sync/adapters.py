"""Unified per-CLI adapter registry (discover, parse, mtime, recycle) for cli_sync."""

from __future__ import annotations

import math
import pathlib
import shutil
import time
from dataclasses import dataclass
from typing import Any, Callable

from .parsers import (
    parse_agy_session,
    parse_claude_session,
    parse_codex_session,
    parse_kiro_session,
)
from .state import needs_sync


@dataclass(frozen=True)
class AgentAdapter:
    name: str
    default_root: Callable[[], pathlib.Path]
    candidates: Callable[[pathlib.Path], list[tuple[pathlib.Path, pathlib.Path | None]]]
    parse: Callable[[pathlib.Path, str], list[dict]]
    effective_mtime: Callable[[pathlib.Path], float]
    delete: Callable[[pathlib.Path, pathlib.Path | None, pathlib.Path], bool]


def _default_mtime(path: pathlib.Path) -> float:
    return path.stat().st_mtime


def _agy_mtime(path: pathlib.Path) -> float:
    mtime = path.stat().st_mtime
    try:
        wst = path.with_name(path.name + "-wal").stat()
        if wst.st_size > 0:
            mtime = max(mtime, wst.st_mtime)
    except FileNotFoundError:
        pass
    return mtime


def _claude_mtime(path: pathlib.Path) -> float:
    mtime = path.stat().st_mtime
    sub_dir = path.parent / path.stem / "subagents"
    if sub_dir.is_dir() and not sub_dir.is_symlink():
        for sf in sub_dir.glob("agent-*.jsonl"):
            try:
                mtime = max(mtime, sf.stat().st_mtime)
            except OSError:
                pass
    return mtime


def _delete_claude(path: pathlib.Path, _parent: pathlib.Path | None, root_resolved: pathlib.Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        if path.exists():
            return False
        sub_root = path.parent / path.stem
        if sub_root.is_dir() and not sub_root.is_symlink():
            if sub_root.resolve().is_relative_to(root_resolved):
                shutil.rmtree(sub_root, ignore_errors=True)
        return True
    except OSError:
        return False


def _delete_codex(path: pathlib.Path, _parent: pathlib.Path | None, _root: pathlib.Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return not path.exists()
    except OSError:
        return False


def _delete_agy(path: pathlib.Path, _parent: pathlib.Path | None, _root: pathlib.Path) -> bool:
    try:
        for suffix in ("", "-wal", "-shm"):
            side = path.with_name(path.name + suffix)
            if side.is_file() and not side.is_symlink():
                side.unlink(missing_ok=True)
        return not path.exists()
    except OSError:
        return False


def _delete_kiro(_path: pathlib.Path, parent_dir: pathlib.Path | None, _root: pathlib.Path) -> bool:
    if parent_dir is None:
        return False
    try:
        shutil.rmtree(parent_dir, ignore_errors=True)
        return not parent_dir.exists()
    except OSError:
        return False


ADAPTERS: dict[str, AgentAdapter] = {
    "claude": AgentAdapter(
        name="claude",
        default_root=lambda: pathlib.Path.home() / ".claude" / "projects",
        candidates=lambda r: [(p, None) for p in sorted(r.glob("*/*.jsonl"))],
        parse=lambda p, capture: parse_claude_session(p, capture=capture),
        effective_mtime=_claude_mtime,
        delete=_delete_claude,
    ),
    "codex": AgentAdapter(
        name="codex",
        default_root=lambda: pathlib.Path.home() / ".codex" / "sessions",
        candidates=lambda r: [(p, None) for p in sorted(r.rglob("rollout-*.jsonl"))],
        parse=lambda p, capture: parse_codex_session(p, capture=capture),
        effective_mtime=_default_mtime,
        delete=_delete_codex,
    ),
    "agy": AgentAdapter(
        name="agy",
        default_root=lambda: pathlib.Path.home() / ".gemini" / "antigravity-cli" / "conversations",
        candidates=lambda r: [(p, None) for p in sorted(r.glob("*.db"))],
        parse=lambda p, capture: parse_agy_session(p, capture=capture),
        effective_mtime=_agy_mtime,
        delete=_delete_agy,
    ),
    "kiro": AgentAdapter(
        name="kiro",
        default_root=lambda: pathlib.Path.home() / ".kiro" / "sessions",
        candidates=lambda r: [(p, p.parent) for p in sorted(r.glob("*/sess_*/messages.jsonl"))],
        parse=lambda p, capture: parse_kiro_session(p, capture=capture),
        effective_mtime=_default_mtime,
        delete=_delete_kiro,
    ),
}


def discover_files(
    agent: str,
    since_hours: float,
    roots: dict[str, pathlib.Path] | None = None,
    now: float | None = None,
) -> list[tuple[str, pathlib.Path]]:
    cur = time.time() if now is None else now
    cutoff = cur - (since_hours * 3600.0) if since_hours > 0 else 0.0
    targets = tuple(ADAPTERS.keys()) if agent == "all" else (agent,)
    found: list[tuple[float, str, pathlib.Path]] = []
    for kind in targets:
        adapter = ADAPTERS[kind]
        root = (roots or {}).get(kind) or adapter.default_root()
        if not root.is_dir():
            continue
        for path, _ in adapter.candidates(root):
            try:
                mtime = adapter.effective_mtime(path)
                if mtime >= cutoff:
                    found.append((mtime, kind, path))
            except OSError:
                continue
    found.sort(key=lambda item: item[0])
    return [(kind, path) for _, kind, path in found]


def prune_synced_sessions(
    agent: str,
    state: dict[str, Any],
    max_age_days: float,
    roots: dict[str, pathlib.Path] | None = None,
    now: float | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Delete local session files already synced to Langfuse and older than max_age_days."""
    if not math.isfinite(max_age_days) or max_age_days <= 0:
        return []
    cur = time.time() if now is None else now
    cutoff = cur - max_age_days * 86400.0
    targets = tuple(ADAPTERS.keys()) if agent == "all" else (agent,)
    pruned: list[str] = []

    for kind in targets:
        adapter = ADAPTERS[kind]
        root_cfg = (roots or {}).get(kind) or adapter.default_root()
        if not root_cfg.is_dir():
            continue
        root_resolved = root_cfg.resolve()

        for path, parent_dir in adapter.candidates(root_cfg):
            if path.is_symlink() or not path.is_file():
                continue
            if parent_dir is not None and (parent_dir.is_symlink() or not parent_dir.is_dir()):
                continue
            try:
                if not path.resolve().is_relative_to(root_resolved):
                    continue
                if parent_dir is not None and not parent_dir.resolve().is_relative_to(root_resolved):
                    continue
            except OSError:
                continue
            if needs_sync(path, state):
                continue
            try:
                if adapter.effective_mtime(path) >= cutoff:
                    continue
            except OSError:
                continue

            if not dry_run:
                if needs_sync(path, state):
                    continue
                if not adapter.delete(path, parent_dir, root_resolved):
                    continue
            pruned.append(str(path))
    return pruned
