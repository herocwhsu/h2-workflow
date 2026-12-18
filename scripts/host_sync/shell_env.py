"""Managed workflow-env.sh and fenced shell rc reconciliation."""

from __future__ import annotations

import os
import pathlib
import platform
import re
import shlex
from typing import Any, Optional

from .io_utils import atomic_write

FENCE_START = "# >>> h2-workflow env >>>"
FENCE_END = "# <<< h2-workflow env <<<"
LEGACY_FENCE_STARTS = ("# >>> pi-workflow env >>>",)
LEGACY_FENCE_ENDS = ("# <<< pi-workflow env <<<",)
ALL_FENCE_STARTS = (FENCE_START, *LEGACY_FENCE_STARTS)
ALL_FENCE_ENDS = (FENCE_END, *LEGACY_FENCE_ENDS)
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
WORKFLOW_ENV_FILENAME = "workflow-env.sh"


def detect_shell_rc(home_dir: pathlib.Path, shell_rc: Optional[pathlib.Path] = None) -> pathlib.Path:
    if shell_rc is not None:
        return shell_rc
    shell_name = pathlib.Path(os.environ.get("SHELL", "")).name.lower()
    if shell_name == "bash":
        if platform.system() == "Darwin" and (home_dir / ".bash_profile").exists():
            return home_dir / ".bash_profile"
        return home_dir / ".bashrc"
    if shell_name == "zsh" or platform.system() == "Darwin":
        return home_dir / ".zshrc"
    if (home_dir / ".zshrc").exists():
        return home_dir / ".zshrc"
    return home_dir / ".bashrc"


def _escape_sh_default(value: str) -> str:
    out = value.replace("\\", "\\\\")
    out = out.replace('"', '\\"')
    out = out.replace("$", "\\$")
    out = out.replace("`", "\\`")
    out = out.replace("}", "\\}")
    return out


def render_workflow_env(env_map: dict[str, Any], warnings: list[str]) -> str:
    lines = [
        "# Managed by h2-workflow (do not edit manually; override in your shell rc above the fence)",
    ]
    for key in sorted(env_map.keys()):
        val = env_map[key]
        if not isinstance(key, str) or not ENV_KEY_RE.match(key):
            warnings.append(f"env: skipped invalid key {key!r}")
            continue
        if val is None or val == "":
            continue
        val_str = str(val)
        if "\n" in val_str or "\r" in val_str:
            warnings.append(f"env: skipped multi-line value for {key}")
            continue
        escaped = _escape_sh_default(val_str)
        lines.append(f'export {key}="${{{key}:-{escaped}}}"')
    return "\n".join(lines) + "\n"


def desired_fence_lines(home_dir: pathlib.Path, pi_agent_dir: pathlib.Path) -> list[str]:
    env_file = pi_agent_dir / WORKFLOW_ENV_FILENAME
    default_env_file = home_dir / ".pi" / "agent" / WORKFLOW_ENV_FILENAME
    if env_file.resolve() == default_env_file.resolve():
        ref = '"$HOME/.pi/agent/workflow-env.sh"'
    else:
        ref = shlex.quote(str(env_file))
    return [
        FENCE_START,
        f"[ -f {ref} ] && source {ref}",
        FENCE_END,
    ]


def reconcile_shell_rc(
    rc_path: pathlib.Path,
    home_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    apply: bool,
    warnings: list[str],
) -> str:
    """Idempotently ensure a single managed source fence in rc_path."""
    desired = desired_fence_lines(home_dir, pi_agent_dir)
    if rc_path.is_symlink() and not rc_path.exists():
        warnings.append(f"shell-rc ({rc_path}): dangling symlink; skipping automatic edit")
        return "skipped"

    existing_text = rc_path.read_text(encoding="utf-8") if rc_path.exists() else ""
    lines = existing_text.splitlines()

    blocks: list[tuple[int, int]] = []
    start_idx: Optional[int] = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped in ALL_FENCE_STARTS:
            if start_idx is not None:
                warnings.append(f"shell-rc ({rc_path}): nested/unclosed start marker; skipping edit")
                return "skipped"
            start_idx = idx
        elif stripped in ALL_FENCE_ENDS:
            if start_idx is None:
                warnings.append(f"shell-rc ({rc_path}): stray end marker; skipping edit")
                return "skipped"
            blocks.append((start_idx, idx))
            start_idx = None
    if start_idx is not None:
        warnings.append(f"shell-rc ({rc_path}): unclosed start marker; skipping edit")
        return "skipped"

    if len(blocks) == 1:
        b_start, b_end = blocks[0]
        if lines[b_start : b_end + 1] == desired:
            return "unchanged"

    if rc_path.is_symlink():
        warnings.append(
            f"shell-rc ({rc_path}): symlink to {rc_path.resolve()}; "
            "skipping automatic edit — add the h2-workflow source line manually"
        )
        return "skipped"

    if blocks:
        new_lines: list[str] = []
        cursor = 0
        for block_num, (b_start, b_end) in enumerate(blocks):
            new_lines.extend(lines[cursor:b_start])
            if block_num == 0:
                new_lines.extend(desired)
            cursor = b_end + 1
        new_lines.extend(lines[cursor:])
        new_text = "\n".join(new_lines) + "\n"
    else:
        if existing_text:
            prefix = existing_text if existing_text.endswith("\n") else existing_text + "\n"
            new_text = prefix + "\n".join(desired) + "\n"
        else:
            new_text = "\n".join(desired) + "\n"

    if new_text == existing_text and rc_path.exists():
        return "unchanged"
    if apply:
        atomic_write(rc_path, new_text, default_mode=0o644)
    return "changed"


def remove_shell_rc_fence(rc_path: pathlib.Path, apply: bool, warnings: list[str]) -> str:
    """Remove every h2-workflow source fence from rc_path, leaving all other lines untouched."""
    if not rc_path.is_file():
        return "absent"
    lines = rc_path.read_text(encoding="utf-8").splitlines()
    kept: list[str] = []
    inside = False
    removed = False
    for line in lines:
        stripped = line.strip()
        if stripped in ALL_FENCE_STARTS:
            if inside:
                warnings.append(f"shell-rc ({rc_path}): nested start marker; skipping edit")
                return "skipped"
            inside = True
            removed = True
        elif stripped in ALL_FENCE_ENDS:
            if not inside:
                warnings.append(f"shell-rc ({rc_path}): stray end marker; skipping edit")
                return "skipped"
            inside = False
        elif not inside:
            kept.append(line)
    if inside:
        warnings.append(f"shell-rc ({rc_path}): unclosed start marker; skipping edit")
        return "skipped"
    if not removed:
        return "unchanged"
    if rc_path.is_symlink():
        warnings.append(f"shell-rc ({rc_path}): symlink to {rc_path.resolve()}; remove the h2-workflow fence manually")
        return "skipped"
    if apply:
        atomic_write(rc_path, ("\n".join(kept) + "\n") if kept else "", default_mode=0o644)
    return "changed"
