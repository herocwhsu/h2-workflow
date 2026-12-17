"""Modular host setup and catalog utilities for pi-workflow."""

from .catalog import (
    LEGACY_KEY_EXPRS,
    detect_key_expr,
    estimate_cost_usd,
    get_outside_agent_models,
    get_provider_configs,
    load_catalog,
)
from .io_utils import DanglingSymlinkError, STATE_FILENAME, SyncLockTimeout, atomic_write, sync_lock
from .profiles import (
    EXTERNAL_SKILLS_DIRNAME,
    HOST_LOCAL_FILENAME,
    discover_active_cli_skills,
    read_host_profiles,
    reconcile_cli_profile_skills,
    reconcile_external_profile_skills,
    reconcile_runtime_lib,
    resolve_active_skill_paths,
    write_host_profiles,
)
from .reconciler import compute_fingerprint, pull_latest, reconcile_models, sync_host
from .uninstall import uninstall_host
from .shell_env import (
    FENCE_END,
    FENCE_START,
    WORKFLOW_ENV_FILENAME,
    desired_fence_lines,
    detect_shell_rc,
    reconcile_shell_rc,
    render_workflow_env,
)

__all__ = [
    "LEGACY_KEY_EXPRS",
    "DanglingSymlinkError",
    "EXTERNAL_SKILLS_DIRNAME",
    "FENCE_END",
    "FENCE_START",
    "HOST_LOCAL_FILENAME",
    "STATE_FILENAME",
    "SyncLockTimeout",
    "WORKFLOW_ENV_FILENAME",
    "atomic_write",
    "compute_fingerprint",
    "desired_fence_lines",
    "detect_key_expr",
    "detect_shell_rc",
    "discover_active_cli_skills",
    "estimate_cost_usd",
    "get_outside_agent_models",
    "get_provider_configs",
    "load_catalog",
    "pull_latest",
    "read_host_profiles",
    "reconcile_cli_profile_skills",
    "reconcile_external_profile_skills",
    "reconcile_models",
    "reconcile_runtime_lib",
    "reconcile_shell_rc",
    "render_workflow_env",
    "resolve_active_skill_paths",
    "sync_host",
    "sync_lock",
    "uninstall_host",
    "write_host_profiles",
]
