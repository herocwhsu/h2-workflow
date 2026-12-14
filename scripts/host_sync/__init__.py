"""Modular host setup and catalog utilities for pi-workflow."""

from .catalog import (
    detect_key_expr,
    estimate_cost_usd,
    get_outside_agent_models,
    get_provider_configs,
    load_catalog,
)
from .io_utils import DanglingSymlinkError, STATE_FILENAME, SyncLockTimeout, atomic_write, sync_lock
from .reconciler import compute_fingerprint, pull_latest, reconcile_models, sync_host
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
    "DanglingSymlinkError",
    "FENCE_END",
    "FENCE_START",
    "STATE_FILENAME",
    "SyncLockTimeout",
    "WORKFLOW_ENV_FILENAME",
    "atomic_write",
    "compute_fingerprint",
    "desired_fence_lines",
    "detect_key_expr",
    "detect_shell_rc",
    "estimate_cost_usd",
    "get_outside_agent_models",
    "get_provider_configs",
    "load_catalog",
    "pull_latest",
    "reconcile_models",
    "reconcile_shell_rc",
    "render_workflow_env",
    "sync_host",
    "sync_lock",
]
