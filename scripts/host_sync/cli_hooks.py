"""CLI Langfuse sync hook reconciliation for Claude Code, Codex CLI, and agy."""

from __future__ import annotations

import json
import pathlib
import re
import shlex
from typing import Any

from .io_utils import DanglingSymlinkError, atomic_write

SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_./:@+-]+$")


def format_sync_cmd(script_path: pathlib.Path, agent: str) -> str:
    raw = str(script_path.resolve())
    quoted = raw if SAFE_PATH_RE.match(raw) else shlex.quote(raw)
    return f"python3 {quoted} --hook-bg {agent}"


def is_sync_hook_cmd(cmd: Any, agent: str) -> bool:
    if not isinstance(cmd, str):
        return False
    return bool(re.search(rf"sync-cli-sessions\.py\b.*--hook-bg\s+{re.escape(agent)}\b", cmd))


def _upsert_grouped_hook_event(
    hooks_root: dict[str, Any],
    event_name: str,
    agent: str,
    desired_cmd: str,
) -> bool:
    entries = hooks_root.get(event_name)
    if entries is None:
        hooks_root[event_name] = [{"hooks": [{"type": "command", "command": desired_cmd}]}]
        return True
    if not isinstance(entries, list):
        return False

    new_entries: list[Any] = []
    found_exact = False
    changed = False

    for group in entries:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            new_entries.append(group)
            continue
        sub_hooks = group["hooks"]
        matching_indices = [
            i for i, h in enumerate(sub_hooks) if isinstance(h, dict) and is_sync_hook_cmd(h.get("command"), agent)
        ]
        if not matching_indices:
            new_entries.append(group)
            continue

        kept_sub: list[Any] = []
        for i, h in enumerate(sub_hooks):
            if i in matching_indices:
                if not found_exact:
                    found_exact = True
                    desired_hook = dict(h)
                    desired_hook["type"] = "command"
                    desired_hook["command"] = desired_cmd
                    if desired_hook != h:
                        changed = True
                    kept_sub.append(desired_hook)
                else:
                    changed = True
            else:
                kept_sub.append(h)

        if kept_sub:
            updated_group = dict(group)
            updated_group["hooks"] = kept_sub
            new_entries.append(updated_group)
        else:
            changed = True

    if not found_exact:
        new_entries.append({"hooks": [{"type": "command", "command": desired_cmd}]})
        changed = True

    if changed:
        hooks_root[event_name] = new_entries
    return changed


def reconcile_grouped_cli_hooks(
    cfg_path: pathlib.Path,
    events: tuple[str, ...],
    agent: str,
    script_path: pathlib.Path,
    apply: bool,
    warnings: list[str],
) -> str:
    if not cfg_path.parent.is_dir():
        return "not-installed"
    if cfg_path.is_symlink() and not cfg_path.exists():
        warnings.append(f"{agent}-hooks: {cfg_path} is a dangling symlink; skipping")
        return "skipped"

    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                warnings.append(f"{agent}-hooks: {cfg_path} is not a JSON object; skipping")
                return "skipped"
        except json.JSONDecodeError as exc:
            warnings.append(f"{agent}-hooks: invalid JSON in {cfg_path} ({exc}); skipping")
            return "skipped"
    else:
        data = {}

    updated = json.loads(json.dumps(data))
    hooks_root = updated.setdefault("hooks", {})
    if not isinstance(hooks_root, dict):
        warnings.append(f"{agent}-hooks: 'hooks' in {cfg_path} is not an object; skipping")
        return "skipped"

    desired_cmd = format_sync_cmd(script_path, agent)
    any_changed = False
    for ev in events:
        if _upsert_grouped_hook_event(hooks_root, ev, agent, desired_cmd):
            any_changed = True

    if not any_changed and cfg_path.is_file():
        return "unchanged"
    if apply:
        try:
            atomic_write(cfg_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
        except DanglingSymlinkError as exc:
            warnings.append(f"{agent}-hooks: {exc}")
            return "skipped"
    return "changed"


def reconcile_agy_hooks(
    cfg_path: pathlib.Path,
    script_path: pathlib.Path,
    apply: bool,
    warnings: list[str],
) -> str:
    if not cfg_path.parent.is_dir():
        return "not-installed"
    if cfg_path.is_symlink() and not cfg_path.exists():
        warnings.append(f"agy-hooks: {cfg_path} is a dangling symlink; skipping")
        return "skipped"

    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                warnings.append(f"agy-hooks: {cfg_path} is not a JSON object; skipping")
                return "skipped"
        except json.JSONDecodeError as exc:
            warnings.append(f"agy-hooks: invalid JSON in {cfg_path} ({exc}); skipping")
            return "skipped"
    else:
        data = {}

    desired_cmd = format_sync_cmd(script_path, "agy")
    desired_block = {
        "Stop": [
            {
                "type": "command",
                "command": desired_cmd,
                "timeout": 10,
            }
        ]
    }
    updated = json.loads(json.dumps(data))

    for block_key in list(updated.keys()):
        if block_key == "langfuse-sync":
            continue
        block = updated.get(block_key)
        if not isinstance(block, dict):
            continue
        block_changed = False
        for ev_name in list(block.keys()):
            ev_list = block.get(ev_name)
            if not isinstance(ev_list, list):
                continue
            filtered = [
                h
                for h in ev_list
                if not (isinstance(h, dict) and is_sync_hook_cmd(h.get("command"), "agy"))
            ]
            if len(filtered) != len(ev_list):
                block_changed = True
                if filtered:
                    block[ev_name] = filtered
                else:
                    del block[ev_name]
        if block_changed and not block:
            del updated[block_key]

    updated["langfuse-sync"] = desired_block
    if cfg_path.is_file() and updated == data:
        return "unchanged"
    if apply:
        try:
            atomic_write(cfg_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
        except DanglingSymlinkError as exc:
            warnings.append(f"agy-hooks: {exc}")
            return "skipped"
    return "changed"
