"""Modular host setup and catalog utilities for h2-workflow."""

from importlib import import_module

_EXPORTS = {
    "catalog": ("LEGACY_KEY_EXPRS", "detect_key_expr", "estimate_cost_usd", "load_catalog"),
    "io_utils": ("DanglingSymlinkError", "STATE_FILENAME", "SyncLockTimeout", "atomic_write", "sync_lock"),
    "profiles": ("EXTERNAL_SKILLS_DIRNAME", "HOST_LOCAL_FILENAME", "discover_active_cli_skills", "read_host_profiles", "reconcile_cli_profile_skills", "reconcile_external_profile_skills", "reconcile_runtime_lib", "resolve_active_skill_paths", "write_host_profiles"),
    "reconciler": ("compute_fingerprint", "pull_latest", "reconcile_models", "sync_host"),
    "uninstall": ("uninstall_host",),
    "shell_env": ("FENCE_END", "FENCE_START", "WORKFLOW_ENV_FILENAME", "desired_fence_lines", "detect_shell_rc", "reconcile_shell_rc", "render_workflow_env"),
}

__all__ = [name for names in _EXPORTS.values() for name in names]


def __getattr__(name):
    for module, names in _EXPORTS.items():
        if name in names:
            value = getattr(import_module(f".{module}", __name__), name)
            globals()[name] = value
            return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(__all__))
