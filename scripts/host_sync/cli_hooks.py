"""CLI hook reconciliation (Langfuse sync, polish-input, safety gates) for Claude Code, Codex CLI, and agy."""

from __future__ import annotations

import json
import pathlib
import re
import shlex
from typing import Any, Callable, Optional

from .io_utils import DanglingSymlinkError, atomic_write

SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_./:@+-]+$")

CLAUDE_EDIT_MATCHER = "Edit|Write|MultiEdit"
CODEX_EDIT_MATCHER = "apply_patch|file_edit|Edit|Write|MultiEdit"
AGY_EDIT_MATCHER = "replace_file_content|write_to_file"
# global-hook.sh keeps its checks within a 280 s budget (H2_HOOK_BUDGET); a hook that outlives
# its timeout is dropped without a word, so this stays above that budget.
GLOBAL_STOP_TIMEOUT = 300


def _quote_path(path: pathlib.Path) -> str:
    raw = str(path.resolve())
    return raw if SAFE_PATH_RE.match(raw) else shlex.quote(raw)


def format_sync_cmd(script_path: pathlib.Path, agent: str) -> str:
    return f"python3 {_quote_path(script_path)} --hook-bg {agent}"


def format_polish_cmd(polish_script: pathlib.Path) -> str:
    return f"python3 {_quote_path(polish_script)}"


def format_global_hook_cmd(global_hook_script: pathlib.Path, agent: str, event: str) -> str:
    return f"bash {_quote_path(global_hook_script)} {agent} {event}"


def is_sync_hook_cmd(cmd: Any, agent: str) -> bool:
    if not isinstance(cmd, str):
        return False
    return bool(re.search(rf"sync-cli-sessions\.py\b.*--hook-bg\s+{re.escape(agent)}\b", cmd))


def is_polish_hook_cmd(cmd: Any) -> bool:
    if not isinstance(cmd, str):
        return False
    return bool(re.search(r"(?:^|[\s/\"'])(?:skills/utils/polish-input/lib|scripts/polish)/polish\.py\b", cmd))


def is_global_hook_cmd(cmd: Any, agent: str, event: str) -> bool:
    if not isinstance(cmd, str):
        return False
    return bool(re.search(rf"global-hook\.sh[\"']?\s+{re.escape(agent)}\s+{re.escape(event)}\b", cmd))


def _upsert_grouped_hook_event(
    hooks_root: dict[str, Any],
    event_name: str,
    match_fn: Callable[[Any], bool],
    desired_cmd: str,
    matcher: Optional[str] = None,
    timeout: Optional[int] = None,
) -> bool:
    def _new_group() -> dict[str, Any]:
        hook_obj: dict[str, Any] = {"type": "command", "command": desired_cmd}
        if timeout is not None:
            hook_obj["timeout"] = timeout
        grp: dict[str, Any] = {}
        if matcher is not None:
            grp["matcher"] = matcher
        grp["hooks"] = [hook_obj]
        return grp

    entries = hooks_root.get(event_name)
    if entries is None:
        hooks_root[event_name] = [_new_group()]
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
            i for i, h in enumerate(sub_hooks) if isinstance(h, dict) and match_fn(h.get("command"))
        ]
        if not matching_indices:
            new_entries.append(group)
            continue

        kept_sub: list[Any] = []
        only_matched = len(matching_indices) == len(sub_hooks)
        for i, h in enumerate(sub_hooks):
            if i in matching_indices:
                if not found_exact:
                    found_exact = True
                    desired_hook = dict(h)
                    desired_hook["type"] = "command"
                    desired_hook["command"] = desired_cmd
                    if timeout is not None:
                        desired_hook["timeout"] = timeout
                    if desired_hook != h:
                        changed = True
                    kept_sub.append(desired_hook)
                else:
                    changed = True
            else:
                kept_sub.append(h)

        if kept_sub:
            updated_group = dict(group)
            if matcher is not None and only_matched and updated_group.get("matcher") != matcher:
                updated_group["matcher"] = matcher
                changed = True
            updated_group["hooks"] = kept_sub
            new_entries.append(updated_group)
        else:
            changed = True

    if not found_exact:
        new_entries.append(_new_group())
        changed = True

    if changed:
        hooks_root[event_name] = new_entries
    return changed


def _remove_grouped_hook_matches(
    hooks_root: dict[str, Any],
    event_name: str,
    match_fn: Callable[[Any], bool],
) -> bool:
    entries = hooks_root.get(event_name)
    if not isinstance(entries, list):
        return False

    new_entries: list[Any] = []
    changed = False
    for group in entries:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            new_entries.append(group)
            continue
        sub_hooks = group["hooks"]
        kept_sub = [h for h in sub_hooks if not (isinstance(h, dict) and match_fn(h.get("command")))]
        if len(kept_sub) != len(sub_hooks):
            changed = True
            if kept_sub:
                updated_group = dict(group)
                updated_group["hooks"] = kept_sub
                new_entries.append(updated_group)
        else:
            new_entries.append(group)

    if changed:
        if new_entries:
            hooks_root[event_name] = new_entries
        else:
            del hooks_root[event_name]
    return changed


def reconcile_grouped_cli_hooks(
    cfg_path: pathlib.Path,
    events: tuple[str, ...],
    agent: str,
    script_path: pathlib.Path,
    apply: bool,
    warnings: list[str],
    polish_script: Optional[pathlib.Path] = None,
    global_hook_script: Optional[pathlib.Path] = None,
    remove_polish: bool = False,
    remove_safety: bool = False,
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

    desired_sync_cmd = format_sync_cmd(script_path, agent)
    any_changed = False
    for ev in events:
        if _upsert_grouped_hook_event(
            hooks_root,
            ev,
            lambda c, a=agent: is_sync_hook_cmd(c, a),
            desired_sync_cmd,
        ):
            any_changed = True

    if polish_script is not None and polish_script.is_file():
        if _upsert_grouped_hook_event(
            hooks_root,
            "UserPromptSubmit",
            is_polish_hook_cmd,
            format_polish_cmd(polish_script),
            matcher="",
        ):
            any_changed = True
    elif remove_polish:
        if _remove_grouped_hook_matches(hooks_root, "UserPromptSubmit", is_polish_hook_cmd):
            any_changed = True

    if global_hook_script is not None and global_hook_script.is_file():
        edit_matcher = CLAUDE_EDIT_MATCHER if agent == "claude" else CODEX_EDIT_MATCHER
        if _upsert_grouped_hook_event(
            hooks_root,
            "PostToolUse",
            lambda c, a=agent: is_global_hook_cmd(c, a, "edit"),
            format_global_hook_cmd(global_hook_script, agent, "edit"),
            matcher=edit_matcher,
        ):
            any_changed = True
        if _upsert_grouped_hook_event(
            hooks_root,
            "Stop",
            lambda c, a=agent: is_global_hook_cmd(c, a, "stop"),
            format_global_hook_cmd(global_hook_script, agent, "stop"),
            timeout=GLOBAL_STOP_TIMEOUT,
        ):
            any_changed = True
        if agent == "claude":
            if _remove_grouped_hook_matches(
                hooks_root,
                "SessionStart",
                lambda c: is_global_hook_cmd(c, "claude", "start"),
            ):
                any_changed = True
    elif remove_safety:
        if _remove_grouped_hook_matches(
            hooks_root, "PostToolUse", lambda c, a=agent: is_global_hook_cmd(c, a, "edit")
        ):
            any_changed = True
        if _remove_grouped_hook_matches(
            hooks_root, "Stop", lambda c, a=agent: is_global_hook_cmd(c, a, "stop")
        ):
            any_changed = True
        if agent == "claude":
            if _remove_grouped_hook_matches(
                hooks_root, "SessionStart", lambda c: is_global_hook_cmd(c, "claude", "start")
            ):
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


def _strip_agy_matches(
    updated: dict[str, Any],
    keep_block: str,
    match_fn: Callable[[Any], bool],
) -> None:
    """Remove matching hook commands from every agy top-level block except `keep_block`."""
    for block_key in list(updated.keys()):
        if block_key == keep_block:
            continue
        block = updated.get(block_key)
        if not isinstance(block, dict):
            continue
        block_changed = False
        for ev_name in list(block.keys()):
            ev_list = block.get(ev_name)
            if not isinstance(ev_list, list):
                continue
            new_ev: list[Any] = []
            ev_changed = False
            for item in ev_list:
                if not isinstance(item, dict):
                    new_ev.append(item)
                    continue
                if isinstance(item.get("hooks"), list):
                    kept_sub = [
                        h for h in item["hooks"] if not (isinstance(h, dict) and match_fn(h.get("command")))
                    ]
                    if len(kept_sub) != len(item["hooks"]):
                        ev_changed = True
                        if kept_sub:
                            updated_item = dict(item)
                            updated_item["hooks"] = kept_sub
                            new_ev.append(updated_item)
                    else:
                        new_ev.append(item)
                elif match_fn(item.get("command")):
                    ev_changed = True
                else:
                    new_ev.append(item)
            if ev_changed:
                block_changed = True
                if new_ev:
                    block[ev_name] = new_ev
                else:
                    del block[ev_name]
        if block_changed and not block:
            del updated[block_key]


def reconcile_agy_hooks(
    cfg_path: pathlib.Path,
    script_path: pathlib.Path,
    apply: bool,
    warnings: list[str],
    polish_script: Optional[pathlib.Path] = None,
    global_hook_script: Optional[pathlib.Path] = None,
    remove_polish: bool = False,
    remove_safety: bool = False,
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

    updated = json.loads(json.dumps(data))

    _strip_agy_matches(updated, "langfuse-sync", lambda c: is_sync_hook_cmd(c, "agy"))
    updated["langfuse-sync"] = {
        "Stop": [
            {
                "type": "command",
                "command": format_sync_cmd(script_path, "agy"),
                "timeout": 10,
            }
        ]
    }

    if polish_script is not None and polish_script.is_file():
        _strip_agy_matches(updated, "polish-input", is_polish_hook_cmd)
        updated["polish-input"] = {
            "PreInvocation": [
                {
                    "type": "command",
                    "command": format_polish_cmd(polish_script),
                }
            ]
        }
    elif remove_polish:
        _strip_agy_matches(updated, "", is_polish_hook_cmd)

    if global_hook_script is not None and global_hook_script.is_file():
        _strip_agy_matches(
            updated,
            "harness-global",
            lambda c: is_global_hook_cmd(c, "agy", "edit") or is_global_hook_cmd(c, "agy", "stop"),
        )
        updated["harness-global"] = {
            "PostToolUse": [
                {
                    "matcher": AGY_EDIT_MATCHER,
                    "hooks": [
                        {
                            "type": "command",
                            "command": format_global_hook_cmd(global_hook_script, "agy", "edit"),
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": format_global_hook_cmd(global_hook_script, "agy", "stop"),
                    "timeout": GLOBAL_STOP_TIMEOUT,
                }
            ],
        }
    elif remove_safety:
        _strip_agy_matches(
            updated,
            "",
            lambda c: is_global_hook_cmd(c, "agy", "edit") or is_global_hook_cmd(c, "agy", "stop"),
        )

    if cfg_path.is_file() and updated == data:
        return "unchanged"
    if apply:
        try:
            atomic_write(cfg_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
        except DanglingSymlinkError as exc:
            warnings.append(f"agy-hooks: {exc}")
            return "skipped"
    return "changed"


def _load_hook_json(cfg_path: pathlib.Path, label: str, warnings: list[str]) -> Optional[dict[str, Any]]:
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        warnings.append(f"{label}: invalid JSON in {cfg_path} ({exc}); skipping")
        return None
    if not isinstance(data, dict):
        warnings.append(f"{label}: {cfg_path} is not a JSON object; skipping")
        return None
    return data


def _owned(match_fn: Callable[[Any], bool], owner_roots: tuple[str, ...]) -> Callable[[Any], bool]:
    """Match only commands that also reference a h2-workflow checkout, so a user's own
    script with the same file name is never removed."""
    return lambda cmd: bool(match_fn(cmd)) and any(root in cmd for root in owner_roots)


def remove_grouped_cli_hooks(
    cfg_path: pathlib.Path,
    events: tuple[str, ...],
    agent: str,
    apply: bool,
    warnings: list[str],
    owner_roots: tuple[str, ...],
) -> str:
    """Remove the h2-workflow-managed hooks (sync, polish, safety) for a grouped-hook CLI."""
    data = _load_hook_json(cfg_path, f"{agent}-hooks", warnings)
    if data is None:
        return "absent"
    hooks_root = data.get("hooks")
    if not isinstance(hooks_root, dict):
        return "unchanged"
    updated = json.loads(json.dumps(data))
    root = updated["hooks"]
    removed = False
    for ev in events:
        removed |= _remove_grouped_hook_matches(root, ev, _owned(lambda c, a=agent: is_sync_hook_cmd(c, a), owner_roots))
    removed |= _remove_grouped_hook_matches(root, "UserPromptSubmit", _owned(is_polish_hook_cmd, owner_roots))
    removed |= _remove_grouped_hook_matches(root, "PostToolUse", _owned(lambda c, a=agent: is_global_hook_cmd(c, a, "edit"), owner_roots))
    removed |= _remove_grouped_hook_matches(root, "Stop", _owned(lambda c, a=agent: is_global_hook_cmd(c, a, "stop"), owner_roots))
    removed |= _remove_grouped_hook_matches(root, "SessionStart", _owned(lambda c, a=agent: is_global_hook_cmd(c, a, "start"), owner_roots))
    if not removed:
        return "unchanged"
    if apply:
        try:
            atomic_write(cfg_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
        except DanglingSymlinkError as exc:
            warnings.append(f"{agent}-hooks: {exc}")
            return "skipped"
    return "changed"


def remove_agy_hooks(cfg_path: pathlib.Path, apply: bool, warnings: list[str], owner_roots: tuple[str, ...]) -> str:
    data = _load_hook_json(cfg_path, "agy-hooks", warnings)
    if data is None:
        return "absent"
    updated = json.loads(json.dumps(data))
    _strip_agy_matches(updated, "", _owned(lambda c: is_sync_hook_cmd(c, "agy"), owner_roots))
    _strip_agy_matches(updated, "", _owned(is_polish_hook_cmd, owner_roots))
    _strip_agy_matches(
        updated,
        "",
        _owned(lambda c: is_global_hook_cmd(c, "agy", "edit") or is_global_hook_cmd(c, "agy", "stop"), owner_roots),
    )
    if updated == data:
        return "unchanged"
    if apply:
        try:
            atomic_write(cfg_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
        except DanglingSymlinkError as exc:
            warnings.append(f"agy-hooks: {exc}")
            return "skipped"
    return "changed"
