"""Reverse of sync_host: remove only what pi-workflow installed on this host."""

from __future__ import annotations

import os
import pathlib
from typing import Any, Optional

from .cli_hooks import remove_agy_hooks, remove_grouped_cli_hooks
from .io_utils import STATE_FILENAME, sync_lock
from .profiles import EXTERNAL_SKILLS_DIRNAME, _is_managed_skill_link
from .shell_env import WORKFLOW_ENV_FILENAME, detect_shell_rc, remove_shell_rc_fence


def _unlink_if_points_into(path: pathlib.Path, roots: tuple[pathlib.Path, ...]) -> bool:
    if not path.is_symlink():
        return False
    try:
        target = path.resolve()
    except OSError:
        target = pathlib.Path(os.readlink(path))
    for root in roots:
        if target == root or str(target).startswith(str(root) + os.sep):
            return True
    return False


def uninstall_host(
    repo_dir: pathlib.Path,
    home_dir: Optional[pathlib.Path] = None,
    pi_agent_dir: Optional[pathlib.Path] = None,
    shell_rc: Optional[pathlib.Path] = None,
    apply: bool = True,
) -> dict[str, Any]:
    repo = repo_dir.resolve()
    home = (home_dir or pathlib.Path.home()).resolve()
    agent_dir = (
        pi_agent_dir
        or pathlib.Path(os.environ.get("PI_CODING_AGENT_DIR", str(home / ".pi" / "agent")))
    ).resolve()
    changed: list[str] = []
    unchanged: list[str] = []
    warnings: list[str] = []

    def record(label: str, status: str) -> None:
        if status == "changed":
            changed.append(label)
        elif status in ("unchanged", "absent"):
            unchanged.append(label)

    def _run() -> None:
        rc_target = detect_shell_rc(home, shell_rc)
        record(f"shell-rc:{rc_target}", remove_shell_rc_fence(rc_target, apply, warnings))

        env_path = agent_dir / WORKFLOW_ENV_FILENAME
        if env_path.is_file() or env_path.is_symlink():
            if apply:
                env_path.unlink()
            changed.append("workflow-env")

        record("claude-hooks", remove_grouped_cli_hooks(home / ".claude" / "settings.json", ("Stop", "SessionEnd"), "claude", apply, warnings))
        record("codex-hooks", remove_grouped_cli_hooks(home / ".codex" / "hooks.json", ("Stop",), "codex", apply, warnings))
        record("agy-hooks", remove_agy_hooks(home / ".gemini" / "config" / "hooks.json", apply, warnings))

        lib_link = agent_dir / "lib.sh"
        if _unlink_if_points_into(lib_link, (repo,)):
            if apply:
                lib_link.unlink()
            changed.append("runtime-lib")

        rules_roots = (repo, pathlib.Path(os.environ["PI_WORKFLOW_RULES"]).resolve()) if os.environ.get("PI_WORKFLOW_RULES") else (repo,)
        for rules_dst in (
            agent_dir / "AGENTS.md",
            home / ".claude" / "CLAUDE.md",
            home / ".codex" / "AGENTS.md",
            home / ".gemini" / "GEMINI.md",
        ):
            if _unlink_if_points_into(rules_dst, rules_roots):
                if apply:
                    rules_dst.unlink()
                changed.append(f"rules-symlink:{rules_dst}")

        managed_roots = ((repo / "skills").resolve(), (agent_dir / EXTERNAL_SKILLS_DIRNAME).resolve())
        for skills_dir in (
            home / ".claude" / "skills",
            home / ".codex" / "skills",
            home / ".gemini" / "antigravity-cli" / "skills",
        ):
            if skills_dir.is_symlink() or not skills_dir.is_dir():
                continue
            for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
                if _is_managed_skill_link(entry, managed_roots):
                    if apply:
                        entry.unlink()
                    changed.append(f"skill-link:{entry}")

    if apply:
        agent_dir.mkdir(parents=True, exist_ok=True)
        with sync_lock(agent_dir):
            _run()
            state = agent_dir / STATE_FILENAME
            if state.is_file():
                state.unlink()
                changed.append("sync-state")
    else:
        _run()

    return {
        "mode": "apply" if apply else "check",
        "repoDir": str(repo),
        "changed": changed,
        "unchanged": unchanged,
        "warnings": warnings,
        "kept": [
            f"{agent_dir / 'host-local.json'} (skill profile choice)",
            f"{agent_dir / EXTERNAL_SKILLS_DIRNAME} (cloned external skills)",
            f"{agent_dir / 'settings.json'} (compaction settings and Pi package entry; use `pi remove`)",
            f"{agent_dir / 'langfuse.env'} (Langfuse credentials)",
            f"{agent_dir / 'langfuse-spool'} (unsent traces)",
        ],
    }
