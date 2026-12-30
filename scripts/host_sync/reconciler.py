"""Core host reconciliation orchestrator for h2-workflow."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
from typing import Any, Optional

import agentfs

from .catalog import LEGACY_KEY_EXPRS, detect_key_expr, load_catalog
from .cli_hooks import reconcile_agy_hooks, reconcile_grouped_cli_hooks
from .io_utils import (
    DanglingSymlinkError,
    LEGACY_STATE_FILENAMES,
    STATE_FILENAME,
    SyncLockTimeout,
    atomic_write,
    iso_now,
    read_text_or_empty,
    sync_lock,
)
from .packages import reconcile_packages
from .profiles import (
    discover_active_cli_skills,
    points_into_renamed_clone,
    read_host_profiles,
    reconcile_cli_profile_skills,
    reconcile_external_profile_skills,
    reconcile_runtime_lib,
    resolve_active_skill_paths,
    write_host_profiles,
)
from .runtime import (
    reconcile_agent_cred_link,
    reconcile_legacy_runtime,
    reconcile_outside_agent_link,
    reconcile_runtime_venv,
    runtime_venv_is_ready,
)
from .shell_env import (
    WORKFLOW_ENV_FILENAME,
    detect_shell_rc,
    reconcile_shell_rc,
    render_workflow_env,
)


def compute_fingerprint(repo_dir: pathlib.Path, host_config: Optional[dict[str, Any]] = None) -> str:
    """Compute a deterministic SHA-256 fingerprint shared with extensions/host-sync.ts."""
    resolved = repo_dir.resolve()
    cfg_raw = read_text_or_empty(resolved / "host-config.json")
    catalog_rel = "catalog.json"
    if isinstance(host_config, dict) and isinstance(host_config.get("catalog"), str) and host_config["catalog"]:
        catalog_rel = host_config["catalog"]
    elif cfg_raw:
        try:
            parsed = json.loads(cfg_raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("catalog"), str) and parsed["catalog"]:
                catalog_rel = parsed["catalog"]
        except json.JSONDecodeError:
            pass
    catalog_raw = read_text_or_empty(resolved / catalog_rel)
    payload = f"v3\n{resolved}\n---host-config---\n{cfg_raw}\n---catalog---\n{catalog_raw}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def reconcile_models(
    repo_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    catalog_rel: str,
    key_mode: str,
    apply: bool,
    warnings: list[str],
    write_static_models: bool = False,
) -> str:
    """Reconcile ~/.pi/agent/models.json against catalog.json.

    By default (`write_static_models=False`), `extensions/kiro-provider.ts`
    registers managed providers dynamically via `pi.registerProvider()`.
    In that mode, any legacy managed provider entry with the default baseUrl is
    pruned from `models.json` so stale static definitions cannot shadow the
    extension, while user-customized providers are preserved untouched.
    """
    catalog = load_catalog(repo_dir / catalog_rel)
    catalog_providers = catalog.get("providers") if isinstance(catalog.get("providers"), dict) else {}
    if not catalog_providers:
        warnings.append(f"models: no providers found in {repo_dir / catalog_rel}")
        return "skipped"

    models_path = pi_agent_dir / "models.json"
    if models_path.is_symlink() and not models_path.exists():
        warnings.append(f"models: {models_path} is a dangling symlink; skipping")
        return "skipped"

    if not write_static_models:
        if not models_path.is_file():
            return "unchanged"
        try:
            existing = json.loads(models_path.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                warnings.append(f"models: {models_path} is not a JSON object; skipping")
                return "skipped"
        except json.JSONDecodeError as exc:
            warnings.append(f"models: invalid JSON in {models_path} ({exc}); skipping")
            return "skipped"

        providers = existing.get("providers")
        if not isinstance(providers, dict):
            return "unchanged"

        updated = json.loads(json.dumps(existing))
        auto_key_expr = detect_key_expr("auto", pi_agent_dir)
        managed_key_exprs = {auto_key_expr, *LEGACY_KEY_EXPRS}
        removed_any = False
        for name, cfg in catalog_providers.items():
            if name not in updated["providers"]:
                continue
            cur = updated["providers"][name]
            default_url = cfg.get("baseUrl") if isinstance(cfg, dict) else None
            # Only prune entries matching both default baseUrl and auto-detected apiKey
            # (preserving custom endpoints or non-default --key-mode choices such as $KIRO_PROXY_KEY)
            if (
                isinstance(cur, dict)
                and cur.get("baseUrl") == default_url
                and cur.get("apiKey") in managed_key_exprs
            ):
                del updated["providers"][name]
                removed_any = True

        if not removed_any:
            return "unchanged"
        if apply:
            try:
                atomic_write(models_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
            except DanglingSymlinkError as exc:
                warnings.append(f"models: {exc}")
                return "skipped"
        return "changed"

    # Legacy/explicit static models.json mode
    key_expr = detect_key_expr(key_mode, pi_agent_dir)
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
    updated.setdefault("$schema", "https://pi.dev/schemas/models.schema.json")
    providers = updated.setdefault("providers", {})
    if not isinstance(providers, dict):
        warnings.append(f"models: 'providers' in {models_path} is not an object; skipping")
        return "skipped"

    for name, raw_cfg in catalog_providers.items():
        cfg = json.loads(json.dumps(raw_cfg))
        if isinstance(cfg, dict) and cfg.get("apiKey") == "__KIRO_API_KEY_EXPR__":
            cfg["apiKey"] = key_expr
        providers[name] = cfg

    if models_path.is_file() and updated == existing:
        return "unchanged"
    if apply:
        try:
            atomic_write(models_path, json.dumps(updated, indent=2) + "\n", default_mode=0o644)
        except DanglingSymlinkError as exc:
            warnings.append(f"models: {exc}")
            return "skipped"
    return "changed"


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
        child_env = dict(os.environ)
        child_env["H2_WORKFLOW_DISABLE_AUTO_SYNC"] = "1"
        upd = subprocess.run(
            [pi_bin, "update", "--extensions"],
            env=child_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if upd.returncode != 0:
            return (False, f"pi update --extensions failed: {(upd.stderr or upd.stdout).strip()}")
        return (True, (upd.stdout or "updated").strip())

    return (False, "no git remote and 'pi' binary not found")


def _is_renamed_clone_rules_link(link: pathlib.Path, rules_src: pathlib.Path) -> bool:
    """A rules link into the pre-rename `pi-workflow/templates` clone that no longer matches the current source."""
    try:
        raw = os.readlink(link)
    except OSError:
        return False
    target = os.path.normpath(os.path.join(str(link.parent), raw))
    return target != str(rules_src) and points_into_renamed_clone(target, "templates")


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
    write_static_models: bool = False,
    profiles: Optional[list[str]] = None,
    lock_timeout_s: float = 15.0,
) -> dict[str, Any]:
    resolved_repo = repo_dir.resolve()
    home = (home_dir or pathlib.Path.home()).resolve()
    agent_dir = (pi_agent_dir or agentfs.agent_dir(home)).resolve()

    if apply:
        try:
            lock_cm = sync_lock(agent_dir, timeout_s=lock_timeout_s)
            with lock_cm:
                result = _sync_host_locked(
                    resolved_repo=resolved_repo,
                    home=home,
                    agent_dir=agent_dir,
                    shell_rc=shell_rc,
                    key_mode=key_mode,
                    apply=True,
                    skip_models=skip_models,
                    skip_env=skip_env,
                    skip_shell_rc=skip_shell_rc,
                    skip_hooks=skip_hooks,
                    skip_packages=skip_packages,
                    install_packages=install_packages,
                    with_rules=with_rules,
                    write_static_models=write_static_models,
                    profiles=profiles,
                    run_venv=False,
                )
            # The SDK venv build can take minutes, so it runs after the lock is released.
            warn_before = len(result["warnings"])
            venv_st = _venv_result(
                resolved_repo, agent_dir, True, install_packages,
                result["changed"], result["unchanged"], result["skipped"], result["warnings"],
            )
            if venv_st == "changed" or len(result["warnings"]) != warn_before:
                state_path = agent_dir / STATE_FILENAME
                try:
                    with sync_lock(agent_dir, timeout_s=lock_timeout_s):
                        raw = json.loads(state_path.read_text(encoding="utf-8"))
                        if isinstance(raw, dict) and raw.get("fingerprint") == result["fingerprint"]:
                            raw["lastChanged"] = result["changed"]
                            raw["warnings"] = result["warnings"]
                            raw["converged"] = (
                                not result["warnings"]
                                and not result["missingPackages"]
                                and not raw.get("missingExternalSkills")
                                and runtime_venv_is_ready(resolved_repo, agent_dir)
                            )
                            atomic_write(state_path, json.dumps(raw, indent=2) + "\n", default_mode=0o644)
                except (OSError, ValueError, DanglingSymlinkError, SyncLockTimeout) as exc:
                    result["warnings"].append(f"state: {exc}")
            return result
        except SyncLockTimeout as exc:
            return {
                "fingerprint": compute_fingerprint(resolved_repo),
                "mode": "apply",
                "repoDir": str(resolved_repo),
                "changed": [],
                "unchanged": [],
                "skipped": ["all (lock held by another sync)"],
                "missingPackages": [],
                "activeProfiles": read_host_profiles(agent_dir),
                "activeSkillPaths": [],
                "warnings": [str(exc)],
                "needsReload": False,
                "needsNewShell": False,
            }

    return _sync_host_locked(
        resolved_repo=resolved_repo,
        home=home,
        agent_dir=agent_dir,
        shell_rc=shell_rc,
        key_mode=key_mode,
        apply=False,
        skip_models=skip_models,
        skip_env=skip_env,
        skip_shell_rc=skip_shell_rc,
        skip_hooks=skip_hooks,
        skip_packages=skip_packages,
        install_packages=install_packages,
        with_rules=with_rules,
        write_static_models=write_static_models,
        profiles=profiles,
    )


def _venv_result(
    repo: pathlib.Path,
    agent_dir: pathlib.Path,
    apply: bool,
    allow_network: bool,
    changed: list[str],
    unchanged: list[str],
    skipped: list[str],
    warnings: list[str],
) -> str:
    st = reconcile_runtime_venv(repo, agent_dir, apply, allow_network, warnings)
    if st == "changed":
        changed.append("runtime-venv")
    elif st == "unchanged":
        unchanged.append("runtime-venv")
    else:
        skipped.append("runtime-venv")
    return st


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
    write_static_models: bool,
    profiles: Optional[list[str]],
    run_venv: bool = True,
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

    # 1. Models (~/.pi/agent/models.json cleanup or static write)
    if skip_models:
        skipped.append("models")
    else:
        catalog_rel = host_cfg.get("catalog") or "catalog.json"
        st = reconcile_models(
            resolved_repo,
            agent_dir,
            catalog_rel,
            key_mode,
            apply,
            warnings,
            write_static_models=write_static_models,
        )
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
        if env_path.is_symlink() and not env_path.exists():
            warnings.append(f"workflow-env: {env_path} is a dangling symlink; skipping")
            skipped.append("workflow-env")
        else:
            desired_env = render_workflow_env(env_map, warnings)
            existing_env = env_path.read_text(encoding="utf-8") if env_path.is_file() else None
            if existing_env == desired_env:
                unchanged.append("workflow-env")
            else:
                if apply:
                    try:
                        atomic_write(env_path, desired_env, default_mode=0o644)
                        changed.append("workflow-env")
                    except DanglingSymlinkError as exc:
                        warnings.append(f"workflow-env: {exc}")
                        skipped.append("workflow-env")
                else:
                    changed.append("workflow-env")

    # 3. Shell rc source fence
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

    # 4. CLI hooks (Langfuse sync, polish-input, safety gates)
    cli_hooks = host_cfg.get("cliHooks") if isinstance(host_cfg.get("cliHooks"), dict) else {}
    sync_script = resolved_repo / "scripts" / "sync-cli-sessions.py"
    polish_script = resolved_repo / "scripts" / "polish" / "polish.py"
    global_hook_script = resolved_repo / "hooks" / "global-hook.sh"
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
            agent_cfg = cli_hooks.get(agent) if isinstance(cli_hooks.get(agent), dict) else {}
            if not agent_cfg.get("enabled", False):
                skipped.append(f"{agent}-hooks (disabled)")
                continue
            st = reconcile_grouped_cli_hooks(
                cfg_file,
                events,
                agent,
                sync_script,
                apply,
                warnings,
                polish_script=polish_script if agent_cfg.get("polish", False) else None,
                global_hook_script=global_hook_script if agent_cfg.get("safety", False) else None,
                remove_polish=(agent_cfg.get("polish") is False),
                remove_safety=(agent_cfg.get("safety") is False),
            )
            if st == "changed":
                changed.append(f"{agent}-hooks")
            elif st == "unchanged":
                unchanged.append(f"{agent}-hooks")
            elif st == "not-installed":
                skipped.append(f"{agent}-hooks (not installed)")
            else:
                skipped.append(f"{agent}-hooks")

        agy_cfg = cli_hooks.get("agy") if isinstance(cli_hooks.get("agy"), dict) else {}
        if not agy_cfg.get("enabled", False):
            skipped.append("agy-hooks (disabled)")
        else:
            st = reconcile_agy_hooks(
                home / ".gemini" / "config" / "hooks.json",
                sync_script,
                apply,
                warnings,
                polish_script=polish_script if agy_cfg.get("polish", False) else None,
                global_hook_script=global_hook_script if agy_cfg.get("safety", False) else None,
                remove_polish=(agy_cfg.get("polish") is False),
                remove_safety=(agy_cfg.get("safety") is False),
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
            skipped.append(f"packages (missing: {', '.join(missing_packages)}; run `pi install`)")
        else:
            unchanged.append("packages")

    # 6. Runtime helper symlink (~/.pi/agent/lib.sh) & host skill profiles
    lib_st = reconcile_runtime_lib(resolved_repo, agent_dir, apply, warnings)
    if lib_st == "changed":
        changed.append("runtime-lib")
    elif lib_st == "unchanged":
        unchanged.append("runtime-lib")
    else:
        skipped.append("runtime-lib")

    cred_st = reconcile_agent_cred_link(resolved_repo, agent_dir, apply, warnings)
    if cred_st == "changed":
        changed.append("agent-cred")
    elif cred_st == "unchanged":
        unchanged.append("agent-cred")
    else:
        skipped.append("agent-cred")

    oa_st = reconcile_outside_agent_link(resolved_repo, agent_dir, apply, warnings)
    if oa_st == "changed":
        changed.append("outside-agent")
    elif oa_st == "unchanged":
        unchanged.append("outside-agent")
    else:
        skipped.append("outside-agent")

    legacy_st = reconcile_legacy_runtime(home, agent_dir, apply, warnings)
    (changed if legacy_st == "changed" else unchanged).append("legacy-runtime")

    if run_venv:
        venv_pending = (
            _venv_result(resolved_repo, agent_dir, apply, install_packages, changed, unchanged, skipped, warnings)
            == "needs-network"
        )
    else:
        venv_pending = not runtime_venv_is_ready(resolved_repo, agent_dir)

    profiles_cfg = host_cfg.get("profiles") if isinstance(host_cfg.get("profiles"), dict) else {}
    valid_profiles = {k for k in profiles_cfg.keys() if isinstance(k, str) and k != "common"}
    if profiles is not None:
        prof_st, active_profiles = write_host_profiles(
            agent_dir, profiles, valid_profiles, apply, warnings
        )
        if prof_st == "changed":
            changed.append("profiles")
        elif prof_st == "unchanged":
            unchanged.append("profiles")
        else:
            skipped.append("profiles")
    else:
        active_profiles = read_host_profiles(agent_dir)

    ext_changed, ext_missing = reconcile_external_profile_skills(
        agent_dir,
        host_cfg,
        active_profiles,
        apply=apply,
        allow_network=install_packages,
        warnings=warnings,
    )
    changed.extend(ext_changed)
    if ext_missing:
        skipped.append(f"external-skills (missing: {', '.join(ext_missing)}; run /workflow-sync apply)")

    active_skill_paths = resolve_active_skill_paths(resolved_repo, agent_dir, host_cfg, active_profiles)

    cli_sk_changed, cli_sk_unchanged, cli_sk_skipped = reconcile_cli_profile_skills(
        resolved_repo,
        home,
        agent_dir,
        host_cfg,
        active_profiles,
        apply,
        warnings,
    )
    changed.extend(cli_sk_changed)
    unchanged.extend(cli_sk_unchanged)
    skipped.extend(cli_sk_skipped)

    # 6b. Pi auto-compaction defaults in ~/.pi/agent/settings.json.
    # A value is written when missing, or updated/removed only when it still equals
    # what a previous sync wrote (so host-config.json edits and removals propagate,
    # while user edits are never overwritten or deleted).
    desired_comp = host_cfg.get("piCompaction")
    settings_path = agent_dir / "settings.json"
    prev_applied: dict[str, Any] = {}
    try:
        prev_state = json.loads((agent_dir / STATE_FILENAME).read_text(encoding="utf-8"))
        if isinstance(prev_state, dict) and isinstance(prev_state.get("piCompaction"), dict):
            prev_applied = prev_state["piCompaction"]
    except (OSError, ValueError):
        prev_applied = {}

    comp_state: Optional[dict[str, Any]] = prev_applied or None
    managed_top_keys = ("enabled", "reserveTokens", "keepRecentTokens")

    def _json_equal(a: Any, b: Any) -> bool:
        if type(a) is not type(b):
            return False
        if isinstance(a, dict):
            return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
        if isinstance(a, list):
            return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
        return a == b

    def _take(cur: dict[str, Any], key: str, want: Any, prev_map: dict[str, Any]) -> bool:
        if key not in cur or (key in prev_map and _json_equal(cur[key], prev_map[key])):
            cur[key] = want
            return True
        return False

    if desired_comp is not None and not isinstance(desired_comp, dict):
        warnings.append("pi-compaction: host-config piCompaction is not a JSON object; leaving settings untouched")
    else:
        raw_desired = desired_comp if isinstance(desired_comp, dict) else {}
        raw_ov = raw_desired.get("modelOverrides")
        if raw_ov is not None and not isinstance(raw_ov, dict):
            warnings.append(
                "pi-compaction: host-config piCompaction.modelOverrides is not a JSON object; leaving settings untouched"
            )
        elif isinstance(raw_ov, dict) and any(not isinstance(v, dict) for v in raw_ov.values()):
            bad_keys = sorted(k for k, v in raw_ov.items() if not isinstance(v, dict))
            warnings.append(
                f"pi-compaction: host-config piCompaction.modelOverrides entries must be JSON objects ({', '.join(bad_keys)}); leaving settings untouched"
            )
        else:
            desired_top = {k: raw_desired[k] for k in managed_top_keys if k in raw_desired}
            desired_ov: dict[str, dict[str, Any]] = dict(raw_ov) if isinstance(raw_ov, dict) else {}

            if desired_top or desired_ov or prev_applied:
                try:
                    current_settings = (
                        json.loads(settings_path.read_text(encoding="utf-8"))
                        if settings_path.is_file()
                        else {}
                    )
                    if not isinstance(current_settings, dict):
                        raise ValueError("settings.json is not a JSON object; leaving it untouched")
                    cur_comp = current_settings.get("compaction")
                    if cur_comp is not None and not isinstance(cur_comp, dict):
                        raise ValueError("'compaction' is not a JSON object; leaving it untouched")
                    merged_comp = dict(cur_comp) if isinstance(cur_comp, dict) else {}
                    next_state: dict[str, Any] = {}
                    for k in managed_top_keys:
                        if k in desired_top:
                            if _take(merged_comp, k, desired_top[k], prev_applied):
                                next_state[k] = desired_top[k]
                        elif k in prev_applied and k in merged_comp and _json_equal(merged_comp[k], prev_applied[k]):
                            del merged_comp[k]

                    prev_ov = (
                        prev_applied.get("modelOverrides")
                        if isinstance(prev_applied.get("modelOverrides"), dict)
                        else {}
                    )
                    if desired_ov or prev_ov:
                        cur_ov = merged_comp.get("modelOverrides")
                        if cur_ov is not None and not isinstance(cur_ov, dict):
                            raise ValueError("'compaction.modelOverrides' is not a JSON object; leaving it untouched")
                        merged_ov = dict(cur_ov) if isinstance(cur_ov, dict) else {}
                        next_ov: dict[str, Any] = {}
                        for model_key, ov_val in desired_ov.items():
                            if _take(merged_ov, model_key, ov_val, prev_ov):
                                next_ov[model_key] = ov_val
                        for model_key, prev_val in prev_ov.items():
                            if (
                                model_key not in desired_ov
                                and model_key in merged_ov
                                and _json_equal(merged_ov[model_key], prev_val)
                            ):
                                del merged_ov[model_key]
                        if merged_ov:
                            merged_comp["modelOverrides"] = merged_ov
                        else:
                            merged_comp.pop("modelOverrides", None)
                        if next_ov:
                            next_state["modelOverrides"] = next_ov

                    updated_settings = dict(current_settings)
                    if merged_comp:
                        updated_settings["compaction"] = merged_comp
                    else:
                        updated_settings.pop("compaction", None)

                    if not _json_equal(updated_settings, current_settings):
                        if apply:
                            atomic_write(settings_path, json.dumps(updated_settings, indent=2) + "\n")
                        changed.append("pi-compaction")
                    else:
                        unchanged.append("pi-compaction")
                    comp_state = next_state or None
                except (OSError, ValueError) as exc:
                    warnings.append(f"pi-compaction: failed to read/update {settings_path}: {exc}")
                    comp_state = prev_applied or None

    # 7. Optional AGENTS.md rules symlink (--with-rules) across Pi + installed CLIs
    if with_rules:
        rules_src = pathlib.Path(
            os.environ.get("H2_WORKFLOW_RULES", str(resolved_repo / "templates" / "AGENTS.md"))
        )
        if rules_src.is_file():
            rule_targets = [
                agent_dir / "AGENTS.md",
                home / ".claude" / "CLAUDE.md",
                home / ".codex" / "AGENTS.md",
                home / ".gemini" / "GEMINI.md",
            ]
            rules_changed = False
            for rules_dst in rule_targets:
                if rules_dst != agent_dir / "AGENTS.md" and not rules_dst.parent.is_dir():
                    continue
                if not rules_dst.exists() and not rules_dst.is_symlink():
                    if apply:
                        rules_dst.symlink_to(rules_src)
                    rules_changed = True
                elif rules_dst.is_symlink() and _is_renamed_clone_rules_link(rules_dst, rules_src):
                    if apply:
                        rules_dst.unlink()
                        rules_dst.symlink_to(rules_src)
                    rules_changed = True
            if rules_changed:
                changed.append("rules-symlink")
            else:
                unchanged.append("rules-symlink")
        else:
            warnings.append(f"rules: source not found at {rules_src}")

    needs_reload = any(
        c in ("models", "workflow-env", "profiles", "pi-compaction")
        or c.startswith("package:")
        or c.startswith("external-skill:")
        for c in changed
    )
    needs_new_shell = any(c == "workflow-env" or c.startswith("shell-rc:") for c in changed)

    if apply:
        state_path = agent_dir / STATE_FILENAME
        state = {
            "schemaVersion": 1,
            "fingerprint": fingerprint,
            "converged": not warnings and not missing_packages and not ext_missing and not venv_pending,
            "repoDir": str(resolved_repo),
            "syncedAt": iso_now(),
            "lastChanged": changed,
            "activeProfiles": active_profiles,
            "missingPackages": missing_packages,
            "missingExternalSkills": ext_missing,
            "warnings": warnings,
        }
        if comp_state:
            state["piCompaction"] = comp_state
        try:
            atomic_write(state_path, json.dumps(state, indent=2) + "\n", default_mode=0o644)
            for legacy_name in LEGACY_STATE_FILENAMES:
                for p in (agent_dir / legacy_name, agent_dir / f"{legacy_name}.lock"):
                    try:
                        p.unlink()
                    except FileNotFoundError:
                        pass
        except DanglingSymlinkError as exc:
            warnings.append(f"state: {exc}")

    return {
        "fingerprint": fingerprint,
        "mode": "apply" if apply else "check",
        "repoDir": str(resolved_repo),
        "changed": changed,
        "unchanged": unchanged,
        "skipped": skipped,
        "activeProfiles": active_profiles,
        "activeSkillPaths": active_skill_paths,
        "missingPackages": missing_packages,
        "warnings": warnings,
        "needsReload": needs_reload,
        "needsNewShell": needs_new_shell,
    }
