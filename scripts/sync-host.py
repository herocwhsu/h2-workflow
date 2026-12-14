#!/usr/bin/env python3
"""Idempotent host-setup reconciler for pi-workflow.

Reads `host-config.json` and `scripts/models.kiro.template.json` from the
pi-workflow package directory and reconciles:
  - ~/.pi/agent/models.json           (managed providers only; preserves others)
  - ~/.pi/agent/workflow-env.sh       (managed defaults using ${VAR:-default})
  - ~/.zshrc or ~/.bashrc             (single idempotent 3-line source fence)
  - ~/.claude/settings.json           (Stop + SessionEnd sync-cli-sessions hook)
  - ~/.codex/hooks.json               (Stop sync-cli-sessions hook)
  - ~/.gemini/config/hooks.json       (langfuse-sync Stop hook)
  - ~/.pi/agent/settings.json         (declared Pi packages check/install)
  - ~/.pi/agent/pi-workflow-sync-state.json (fingerprint for Pi auto-sync)

Uses Python stdlib only. Every write is atomic and skipped when already in sync.
Never touches secrets (~/.pi/agent/langfuse.env, auth.json, Keychain).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

FENCE_START = "# >>> pi-workflow env >>>"
FENCE_END = "# <<< pi-workflow env <<<"
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_./:@+-]+$")
STATE_FILENAME = "pi-workflow-sync-state.json"
WORKFLOW_ENV_FILENAME = "workflow-env.sh"


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write(path: pathlib.Path, content: str, default_mode: Optional[int] = None) -> None:
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = None
    if target.exists():
        mode = target.stat().st_mode & 0o777
    elif default_mode is not None:
        mode = default_mode

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _sync_lock(agent_dir: pathlib.Path) -> Iterator[None]:
    agent_dir.mkdir(parents=True, exist_ok=True)
    lock_path = agent_dir / f"{STATE_FILENAME}.lock"
    with open(lock_path, "w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _read_text_or_empty(path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def compute_fingerprint(repo_dir: pathlib.Path, host_config: Optional[dict[str, Any]] = None) -> str:
    """Compute a deterministic fingerprint shared with extensions/host-sync.ts."""
    resolved = repo_dir.resolve()
    cfg_path = resolved / "host-config.json"
    cfg_raw = _read_text_or_empty(cfg_path)
    tpl_rel = "scripts/models.kiro.template.json"
    if isinstance(host_config, dict) and isinstance(host_config.get("modelsTemplate"), str):
        tpl_rel = host_config["modelsTemplate"]
    elif cfg_raw:
        try:
            parsed = json.loads(cfg_raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("modelsTemplate"), str):
                tpl_rel = parsed["modelsTemplate"]
        except json.JSONDecodeError:
            pass
    tpl_raw = _read_text_or_empty(resolved / tpl_rel)
    payload = f"v1\n{resolved}\n---host-config---\n{cfg_raw}\n---models-template---\n{tpl_raw}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def detect_key_expr(mode: str = "auto") -> str:
    resolved_mode = mode
    if resolved_mode == "auto":
        if platform.system() == "Darwin" and shutil.which("security"):
            resolved_mode = "keychain"
        elif shutil.which("secret-tool"):
            resolved_mode = "secret-tool"
        else:
            resolved_mode = "env"

    if resolved_mode == "keychain":
        return '!security find-generic-password -s "agent-skills-setup:kiro-gateway" -a "proxy-key" -w'
    if resolved_mode == "secret-tool":
        return "!secret-tool lookup service agent-skills-setup:kiro-gateway account proxy-key"
    if resolved_mode == "env":
        return "$KIRO_PROXY_KEY"
    raise ValueError(f"Invalid key_mode: {mode} (expected auto|keychain|secret-tool|env)")


def detect_shell_rc(home_dir: pathlib.Path, shell_rc: Optional[pathlib.Path] = None) -> pathlib.Path:
    if shell_rc is not None:
        return shell_rc
    shell_name = pathlib.Path(os.environ.get("SHELL", "")).name.lower()
    if shell_name == "bash":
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
        "# Managed by pi-workflow (do not edit manually; override in your shell rc above the fence)",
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


def _desired_fence_lines(home_dir: pathlib.Path, pi_agent_dir: pathlib.Path) -> list[str]:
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
    """Idempotently ensure a single managed source fence in rc_path.

    Returns 'changed', 'unchanged', or 'skipped'.
    """
    desired = _desired_fence_lines(home_dir, pi_agent_dir)
    existing_text = rc_path.read_text(encoding="utf-8") if rc_path.exists() else ""
    lines = existing_text.splitlines()

    blocks: list[tuple[int, int]] = []
    start_idx: Optional[int] = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped == FENCE_START:
            if start_idx is not None:
                warnings.append(f"shell-rc ({rc_path}): nested/unclosed start marker; skipping edit")
                return "skipped"
            start_idx = idx
        elif stripped == FENCE_END:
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
            "skipping automatic edit — add the pi-workflow source line manually"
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
        _atomic_write(rc_path, new_text, default_mode=0o644)
    return "changed"


def reconcile_models(
    repo_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    models_rel: str,
    key_mode: str,
    apply: bool,
    warnings: list[str],
) -> str:
    tpl_path = repo_dir / models_rel
    if not tpl_path.is_file():
        warnings.append(f"models: template not found at {tpl_path}")
        return "skipped"

    tpl = json.loads(tpl_path.read_text(encoding="utf-8"))
    key_expr = detect_key_expr(key_mode)
    for provider in tpl.get("providers", {}).values():
        if isinstance(provider, dict) and provider.get("apiKey") == "__KIRO_API_KEY_EXPR__":
            provider["apiKey"] = key_expr

    models_path = pi_agent_dir / "models.json"
    if models_path.is_file():
        try:
            existing = json.loads(models_path.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                warnings.append(f"models: {models_path} is not a JSON object; skipping")
                return "skipped"
        except json.JSONDecodeError as exc:
            warnings.append(f"models: invalid JSON in {models_path} ({exc}); skipping")
            return "skipped"
    else:
        existing = {}

    updated = json.loads(json.dumps(existing))
    if "$schema" in tpl and "$schema" not in updated:
        updated["$schema"] = tpl["$schema"]
    providers = updated.setdefault("providers", {})
    if not isinstance(providers, dict):
        warnings.append(f"models: 'providers' in {models_path} is not an object; skipping")
        return "skipped"

    for name, cfg in tpl.get("providers", {}).items():
        providers[name] = cfg

    if models_path.is_file() and updated == existing:
        return "unchanged"

    if apply:
        _atomic_write(models_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
    return "changed"


def _format_sync_cmd(script_path: pathlib.Path, agent: str) -> str:
    raw = str(script_path.resolve())
    quoted = raw if SAFE_PATH_RE.match(raw) else shlex.quote(raw)
    return f"python3 {quoted} --hook-bg {agent}"


def _is_sync_hook_cmd(cmd: Any, agent: str) -> bool:
    if not isinstance(cmd, str):
        return False
    return bool(re.search(rf"sync-cli-sessions\.py\b.*--hook-bg\s+{re.escape(agent)}\b", cmd))


def _upsert_grouped_hook_event(
    hooks_root: dict[str, Any],
    event_name: str,
    agent: str,
    desired_cmd: str,
) -> bool:
    """Upsert and deduplicate a sync-cli-sessions entry inside hooks[event_name]."""
    entries = hooks_root.get(event_name)
    if entries is None:
        hooks_root[event_name] = [
            {"hooks": [{"type": "command", "command": desired_cmd}]}
        ]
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
            i for i, h in enumerate(sub_hooks) if isinstance(h, dict) and _is_sync_hook_cmd(h.get("command"), agent)
        ]
        if not matching_indices:
            new_entries.append(group)
            continue

        # Remove sync entries from this group if we already kept one; otherwise update first in place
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


def _reconcile_grouped_cli_hooks(
    cfg_path: pathlib.Path,
    events: tuple[str, ...],
    agent: str,
    script_path: pathlib.Path,
    apply: bool,
    warnings: list[str],
) -> str:
    if not cfg_path.parent.is_dir():
        return "not-installed"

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

    desired_cmd = _format_sync_cmd(script_path, agent)
    any_changed = False
    for ev in events:
        if _upsert_grouped_hook_event(hooks_root, ev, agent, desired_cmd):
            any_changed = True

    if not any_changed and cfg_path.is_file():
        return "unchanged"
    if apply:
        _atomic_write(cfg_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
    return "changed"


def _reconcile_agy_hooks(
    cfg_path: pathlib.Path,
    script_path: pathlib.Path,
    apply: bool,
    warnings: list[str],
) -> str:
    if not cfg_path.parent.is_dir():
        return "not-installed"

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

    desired_cmd = _format_sync_cmd(script_path, "agy")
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

    # Deduplicate legacy --hook-bg agy entries stored under any other top-level key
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
                if not (isinstance(h, dict) and _is_sync_hook_cmd(h.get("command"), "agy"))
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
        _atomic_write(cfg_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
    return "changed"


def _normalize_pkg_id(spec: str) -> str:
    s = spec.strip()
    if s.startswith("npm:"):
        rest = s[4:]
        # Strip trailing @version (keeping @scope/name)
        if rest.startswith("@"):
            parts = rest.split("/", 1)
            if len(parts) == 2 and "@" in parts[1]:
                rest = f"{parts[0]}/{parts[1].split('@', 1)[0]}"
        elif "@" in rest:
            rest = rest.split("@", 1)[0]
        return f"npm:{rest}"
    if s.startswith("git:") or s.startswith("https://") or s.startswith("http://"):
        return s.split("@", 1)[0].rstrip("/")
    return s


def reconcile_packages(
    pi_agent_dir: pathlib.Path,
    desired_packages: list[str],
    apply: bool,
    install_packages: bool,
    warnings: list[str],
) -> tuple[list[str], list[str], bool]:
    """Check declared Pi packages; optionally install missing ones via `pi install`.

    Returns (changed_labels, missing_remaining, any_changed).
    """
    if not desired_packages:
        return ([], [], False)

    settings_path = pi_agent_dir / "settings.json"
    installed_ids: set[str] = set()
    if settings_path.is_file():
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            for item in settings.get("packages", []) or []:
                if isinstance(item, str):
                    installed_ids.add(_normalize_pkg_id(item))
                elif isinstance(item, dict) and isinstance(item.get("source"), str):
                    installed_ids.add(_normalize_pkg_id(item["source"]))
        except (json.JSONDecodeError, OSError) as exc:
            warnings.append(f"packages: could not read {settings_path} ({exc})")

    missing = [pkg for pkg in desired_packages if _normalize_pkg_id(pkg) not in installed_ids]
    if not missing:
        return ([], [], False)

    if not apply:
        return ([f"package:{p}" for p in missing], missing, True)

    if not install_packages:
        return ([], missing, False)

    pi_bin = shutil.which("pi")
    if not pi_bin:
        warnings.append(f"packages: 'pi' not on PATH; install manually: pi install {' '.join(missing)}")
        return ([], missing, False)

    installed_now: list[str] = []
    still_missing: list[str] = []
    for pkg in missing:
        try:
            proc = subprocess.run(
                [pi_bin, "install", pkg],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode == 0:
                installed_now.append(f"package:{pkg}")
            else:
                still_missing.append(pkg)
                err = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["unknown error"]
                warnings.append(f"packages: `pi install {pkg}` failed: {err[0]}")
        except (OSError, subprocess.SubprocessError) as exc:
            still_missing.append(pkg)
            warnings.append(f"packages: `pi install {pkg}` failed: {exc}")
    return (installed_now, still_missing, bool(installed_now))


def pull_latest(repo_dir: pathlib.Path) -> tuple[bool, str]:
    resolved = repo_dir.resolve()
    if (resolved / ".git").exists():
        remotes = subprocess.run(
            ["git", "-C", str(resolved), "remote"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if remotes.returncode == 0 and remotes.stdout.strip():
            status = subprocess.run(
                ["git", "-C", str(resolved), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if status.stdout.strip():
                return (False, f"git working tree is dirty in {resolved}; skipped git pull")
            pull = subprocess.run(
                ["git", "-C", str(resolved), "pull", "--ff-only"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if pull.returncode != 0:
                return (False, f"git pull failed: {(pull.stderr or pull.stdout).strip()}")
            return (True, (pull.stdout or "up to date").strip())

    pi_bin = shutil.which("pi")
    if pi_bin:
        upd = subprocess.run(
            [pi_bin, "update", "--extensions"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if upd.returncode != 0:
            return (False, f"pi update --extensions failed: {(upd.stderr or upd.stdout).strip()}")
        return (True, (upd.stdout or "updated").strip())

    return (False, "no git remote and 'pi' binary not found")


def sync_host(
    repo_dir: pathlib.Path,
    home_dir: Optional[pathlib.Path] = None,
    pi_agent_dir: Optional[pathlib.Path] = None,
    shell_rc: Optional[pathlib.Path] = None,
    key_mode: str = "auto",
    apply: bool = True,
    skip_models: bool = False,
    skip_env: bool = False,
    skip_shell_rc: bool = False,
    skip_hooks: bool = False,
    skip_packages: bool = False,
    install_packages: bool = True,
    with_rules: bool = False,
) -> dict[str, Any]:
    resolved_repo = repo_dir.resolve()
    home = (home_dir or pathlib.Path.home()).resolve()
    agent_dir = (
        pi_agent_dir
        or pathlib.Path(os.environ.get("PI_CODING_AGENT_DIR", str(home / ".pi" / "agent")))
    ).resolve()

    lock_cm = _sync_lock(agent_dir) if apply else contextlib.nullcontext()
    with lock_cm:
        return _sync_host_locked(
            resolved_repo=resolved_repo,
            home=home,
            agent_dir=agent_dir,
            shell_rc=shell_rc,
            key_mode=key_mode,
            apply=apply,
            skip_models=skip_models,
            skip_env=skip_env,
            skip_shell_rc=skip_shell_rc,
            skip_hooks=skip_hooks,
            skip_packages=skip_packages,
            install_packages=install_packages,
            with_rules=with_rules,
        )


def _sync_host_locked(
    resolved_repo: pathlib.Path,
    home: pathlib.Path,
    agent_dir: pathlib.Path,
    shell_rc: Optional[pathlib.Path],
    key_mode: str,
    apply: bool,
    skip_models: bool,
    skip_env: bool,
    skip_shell_rc: bool,
    skip_hooks: bool,
    skip_packages: bool,
    install_packages: bool,
    with_rules: bool,
) -> dict[str, Any]:
    cfg_path = resolved_repo / "host-config.json"
    host_cfg: dict[str, Any] = {}
    warnings: list[str] = []
    if cfg_path.is_file():
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                host_cfg = parsed
            else:
                warnings.append(f"host-config.json is not a JSON object: {cfg_path}")
        except json.JSONDecodeError as exc:
            warnings.append(f"invalid host-config.json ({exc})")
    else:
        warnings.append(f"host-config.json not found at {cfg_path}")

    fingerprint = compute_fingerprint(resolved_repo, host_cfg)
    changed: list[str] = []
    unchanged: list[str] = []
    skipped: list[str] = []

    if apply:
        agent_dir.mkdir(parents=True, exist_ok=True)

    # 1. Models (~/.pi/agent/models.json)
    if skip_models:
        skipped.append("models")
    else:
        models_rel = host_cfg.get("modelsTemplate") or "scripts/models.kiro.template.json"
        st = reconcile_models(resolved_repo, agent_dir, models_rel, key_mode, apply, warnings)
        if st == "changed":
            changed.append("models")
        elif st == "unchanged":
            unchanged.append("models")
        else:
            skipped.append("models")

    # 2. Managed env file (~/.pi/agent/workflow-env.sh)
    env_map = host_cfg.get("env") if isinstance(host_cfg.get("env"), dict) else {}
    if skip_env:
        skipped.append("workflow-env")
    else:
        env_path = agent_dir / WORKFLOW_ENV_FILENAME
        desired_env = render_workflow_env(env_map, warnings)
        existing_env = env_path.read_text(encoding="utf-8") if env_path.is_file() else None
        if existing_env == desired_env:
            unchanged.append("workflow-env")
        else:
            if apply:
                _atomic_write(env_path, desired_env, default_mode=0o644)
            changed.append("workflow-env")

    # 3. Shell rc source fence (~/.zshrc or ~/.bashrc)
    if skip_shell_rc:
        skipped.append("shell-rc")
    else:
        rc_target = detect_shell_rc(home, shell_rc)
        st = reconcile_shell_rc(rc_target, home, agent_dir, apply, warnings)
        label = f"shell-rc:{rc_target}"
        if st == "changed":
            changed.append(label)
        elif st == "unchanged":
            unchanged.append(label)
        else:
            skipped.append(label)

    # 4. CLI Langfuse sync hooks
    cli_hooks = host_cfg.get("cliHooks") if isinstance(host_cfg.get("cliHooks"), dict) else {}
    sync_script = resolved_repo / "scripts" / "sync-cli-sessions.py"
    if skip_hooks:
        skipped.append("cli-hooks")
    elif not sync_script.is_file():
        warnings.append(f"cli-hooks: sync script not found at {sync_script}")
        skipped.append("cli-hooks")
    else:
        hook_specs = [
            ("claude", home / ".claude" / "settings.json", ("Stop", "SessionEnd")),
            ("codex", home / ".codex" / "hooks.json", ("Stop",)),
        ]
        for agent, cfg_file, events in hook_specs:
            if not (cli_hooks.get(agent) or {}).get("enabled", False):
                skipped.append(f"{agent}-hooks (disabled)")
                continue
            st = _reconcile_grouped_cli_hooks(cfg_file, events, agent, sync_script, apply, warnings)
            if st == "changed":
                changed.append(f"{agent}-hooks")
            elif st == "unchanged":
                unchanged.append(f"{agent}-hooks")
            elif st == "not-installed":
                skipped.append(f"{agent}-hooks (not installed)")
            else:
                skipped.append(f"{agent}-hooks")

        if not (cli_hooks.get("agy") or {}).get("enabled", False):
            skipped.append("agy-hooks (disabled)")
        else:
            st = _reconcile_agy_hooks(
                home / ".gemini" / "config" / "hooks.json",
                sync_script,
                apply,
                warnings,
            )
            if st == "changed":
                changed.append("agy-hooks")
            elif st == "unchanged":
                unchanged.append("agy-hooks")
            elif st == "not-installed":
                skipped.append("agy-hooks (not installed)")
            else:
                skipped.append("agy-hooks")

    # 5. Pi packages
    desired_pkgs = [p for p in (host_cfg.get("packages") or []) if isinstance(p, str)]
    missing_packages: list[str] = []
    if skip_packages:
        skipped.append("packages")
    else:
        pkg_items, missing_packages, pkg_changed = reconcile_packages(
            agent_dir, desired_pkgs, apply, install_packages, warnings
        )
        if pkg_changed:
            changed.extend(pkg_items)
        elif missing_packages:
            skipped.append("packages (missing; run apply to install)")
        else:
            unchanged.append("packages")

    # 6. Optional AGENTS.md rules symlink (--with-rules)
    if with_rules:
        rules_src = pathlib.Path(os.environ.get("PI_WORKFLOW_RULES", str(resolved_repo / "templates" / "AGENTS.md")))
        rules_dst = agent_dir / "AGENTS.md"
        if rules_src.is_file():
            if not rules_dst.exists() and not rules_dst.is_symlink():
                if apply:
                    rules_dst.symlink_to(rules_src)
                changed.append("rules-symlink")
            else:
                unchanged.append("rules-symlink")
        else:
            warnings.append(f"rules: source not found at {rules_src}")

    needs_reload = any(
        c == "models" or c == "workflow-env" or c.startswith("package:") for c in changed
    )
    needs_new_shell = any(c == "workflow-env" or c.startswith("shell-rc:") for c in changed)

    if apply:
        state_path = agent_dir / STATE_FILENAME
        state = {
            "schemaVersion": 1,
            "fingerprint": fingerprint,
            "repoDir": str(resolved_repo),
            "syncedAt": _iso_now(),
            "lastChanged": changed,
            "missingPackages": missing_packages,
            "warnings": warnings,
        }
        _atomic_write(state_path, json.dumps(state, indent=2) + "\n", default_mode=0o644)

    return {
        "fingerprint": fingerprint,
        "mode": "apply" if apply else "check",
        "repoDir": str(resolved_repo),
        "changed": changed,
        "unchanged": unchanged,
        "skipped": skipped,
        "missingPackages": missing_packages,
        "warnings": warnings,
        "needsReload": needs_reload,
        "needsNewShell": needs_new_shell,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Idempotently sync pi-workflow host setup.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--apply", action="store_true", help="Apply updates idempotently (default)")
    mode_group.add_argument("--check", action="store_true", help="Dry-run; report pending changes only")
    parser.add_argument("--pull", action="store_true", help="Pull latest pi-workflow before applying")
    parser.add_argument("--repo-dir", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parent.parent)
    parser.add_argument("--home", type=pathlib.Path, default=None)
    parser.add_argument("--pi-agent-dir", type=pathlib.Path, default=None)
    parser.add_argument("--shell-rc", type=pathlib.Path, default=None)
    parser.add_argument("--key-mode", choices=["auto", "keychain", "secret-tool", "env"], default="auto")
    parser.add_argument("--skip-models", action="store_true")
    parser.add_argument("--skip-env", action="store_true")
    parser.add_argument("--skip-shell-rc", action="store_true")
    parser.add_argument("--skip-hooks", action="store_true")
    parser.add_argument("--skip-packages", action="store_true")
    parser.add_argument("--no-install-packages", action="store_true")
    parser.add_argument("--with-rules", action="store_true")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary")
    args = parser.parse_args(argv)

    pull_info: Optional[dict[str, Any]] = None
    if args.pull:
        ok, msg = pull_latest(args.repo_dir)
        pull_info = {"ok": ok, "message": msg}

    res = sync_host(
        repo_dir=args.repo_dir,
        home_dir=args.home,
        pi_agent_dir=args.pi_agent_dir,
        shell_rc=args.shell_rc,
        key_mode=args.key_mode,
        apply=not args.check,
        skip_models=args.skip_models,
        skip_env=args.skip_env,
        skip_shell_rc=args.skip_shell_rc,
        skip_hooks=args.skip_hooks,
        skip_packages=args.skip_packages,
        install_packages=not args.no_install_packages,
        with_rules=args.with_rules,
    )
    if pull_info is not None:
        res["pull"] = pull_info

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if pull_info is not None:
            status_lbl = "OK" if pull_info["ok"] else "WARN"
            print(f"[sync-host] pull ({status_lbl}): {pull_info['message']}")
        verb = "Would update" if args.check else "Updated"
        if res["changed"]:
            print(f"[sync-host] {verb}: {', '.join(res['changed'])}")
        else:
            print("[sync-host] Already in sync (0 changes).")
        if res["unchanged"]:
            print(f"[sync-host] Unchanged: {', '.join(res['unchanged'])}")
        if res["skipped"]:
            print(f"[sync-host] Skipped: {', '.join(res['skipped'])}")
        for w in res["warnings"]:
            print(f"[sync-host] WARN: {w}", file=sys.stderr)
        if not args.check and res["needsReload"]:
            print("[sync-host] Run /reload inside Pi (or restart Pi) to apply model/package changes.")
        if not args.check and res["needsNewShell"]:
            print("[sync-host] Open a new shell (or source your shell rc) for standalone CLI env updates.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
