"""Reverse of sync_host: remove only what h2-workflow installed on this host."""

from __future__ import annotations

import json
import os
import pathlib
from typing import Any, Optional

import agentfs

from .cli_hooks import remove_agy_hooks, remove_grouped_cli_hooks
from .io_utils import STATE_FILENAME, atomic_write, iso_now, sync_lock
from .profiles import EXTERNAL_SKILLS_DIRNAME, _is_managed_skill_link
from .reconciler import compute_fingerprint
from .shell_env import WORKFLOW_ENV_FILENAME, detect_shell_rc, remove_shell_rc_fence

ENV_FILE_MARKER = "# Managed by h2-workflow"
LEGACY_ENV_FILE_MARKERS = ("# Managed by pi-workflow",)


def _link_target(link: pathlib.Path) -> Optional[str]:
    """Absolute, normalised target of one symlink hop (not the final resolution)."""
    if not link.is_symlink():
        return None
    raw = os.readlink(link)
    return os.path.normpath(os.path.join(str(link.parent), raw))


def _points_to(link: pathlib.Path, candidates: set[str]) -> bool:
    target = _link_target(link)
    return target is not None and target in candidates


def _path_variants(path: pathlib.Path) -> set[str]:
    return {os.path.normpath(str(path)), os.path.normpath(os.path.realpath(path))}


def _previous_repo_dir(agent_dir: pathlib.Path) -> Optional[pathlib.Path]:
    try:
        state = json.loads((agent_dir / STATE_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    repo = state.get("repoDir") if isinstance(state, dict) else None
    return pathlib.Path(repo) if isinstance(repo, str) and repo else None


def uninstall_host(
    repo_dir: pathlib.Path,
    home_dir: Optional[pathlib.Path] = None,
    pi_agent_dir: Optional[pathlib.Path] = None,
    shell_rc: Optional[pathlib.Path] = None,
    apply: bool = True,
) -> dict[str, Any]:
    repo = repo_dir.resolve()
    home = (home_dir or pathlib.Path.home()).resolve()
    agent_dir = (pi_agent_dir or agentfs.agent_dir(home)).resolve()

    repos = [repo]
    prev_repo = _previous_repo_dir(agent_dir)
    if prev_repo is not None and prev_repo.resolve() not in repos:
        repos.append(prev_repo.resolve())
    owner_roots = tuple(str(r) for r in repos)

    lib_targets = {v for r in repos for v in _path_variants(r / "lib" / "lib.sh")}
    cred_targets = {v for r in repos for v in _path_variants(r / "scripts" / "credentials" / "agent-cred")}
    oa_targets = {v for r in repos for v in _path_variants(r / "scripts" / "outside-agent.sh")}
    rules_targets = {v for r in repos for v in _path_variants(r / "templates" / "AGENTS.md")}
    if os.environ.get("H2_WORKFLOW_RULES"):
        rules_targets |= _path_variants(pathlib.Path(os.environ["H2_WORKFLOW_RULES"]))
    managed_roots = tuple(
        {(r / "skills").resolve() for r in repos} | {(agent_dir / EXTERNAL_SKILLS_DIRNAME).resolve()}
    )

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
        if env_path.is_file() and not env_path.is_symlink():
            first = env_path.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
            if first and first[0].startswith((ENV_FILE_MARKER, *LEGACY_ENV_FILE_MARKERS)):
                if apply:
                    env_path.unlink()
                changed.append("workflow-env")
            else:
                warnings.append(f"workflow-env: {env_path} was not written by h2-workflow; kept")

        record("claude-hooks", remove_grouped_cli_hooks(home / ".claude" / "settings.json", ("Stop", "SessionEnd"), "claude", apply, warnings, owner_roots))
        record("codex-hooks", remove_grouped_cli_hooks(home / ".codex" / "hooks.json", ("Stop",), "codex", apply, warnings, owner_roots))
        record("agy-hooks", remove_agy_hooks(home / ".gemini" / "config" / "hooks.json", apply, warnings, owner_roots))

        lib_link = agent_dir / "lib.sh"
        if _points_to(lib_link, lib_targets):
            if apply:
                lib_link.unlink()
            changed.append("runtime-lib")

        cred_link = agent_dir / "bin" / "agent-cred"
        if _points_to(cred_link, cred_targets):
            if apply:
                cred_link.unlink()
            changed.append("agent-cred")

        oa_link = agent_dir / "bin" / "outside-agent"
        if _points_to(oa_link, oa_targets):
            if apply:
                oa_link.unlink()
            changed.append("outside-agent")

        for rules_dst in (
            agent_dir / "AGENTS.md",
            home / ".claude" / "CLAUDE.md",
            home / ".codex" / "AGENTS.md",
            home / ".gemini" / "GEMINI.md",
        ):
            if _points_to(rules_dst, rules_targets):
                if apply:
                    rules_dst.unlink()
                changed.append(f"rules-symlink:{rules_dst}")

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
            # Tombstone instead of deleting the state: Pi's host-sync extension re-applies
            # whenever the state is missing or stale, which would undo this uninstall.
            try:
                already = json.loads((agent_dir / STATE_FILENAME).read_text(encoding="utf-8")).get("uninstalled") is True
            except (OSError, ValueError, AttributeError):
                already = False
            if not already:
                tombstone = {
                    "schemaVersion": 1,
                    "uninstalled": True,
                    "fingerprint": compute_fingerprint(repo),
                    "repoDir": str(repo),
                    "syncedAt": iso_now(),
                }
                atomic_write(agent_dir / STATE_FILENAME, json.dumps(tombstone, indent=2) + "\n", default_mode=0o644)
                changed.append("sync-state (marked uninstalled; `setup-host.sh` re-enables)")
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
