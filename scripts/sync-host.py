#!/usr/bin/env python3
"""CLI entrypoint for idempotent h2-workflow host setup reconciliation."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Any, Optional

_SCRIPTS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from host_sync import (  # noqa: E402
    DanglingSymlinkError,
    LEGACY_KEY_EXPRS,
    STATE_FILENAME,
    SyncLockTimeout,
    WORKFLOW_ENV_FILENAME,
    atomic_write as _atomic_write,
    compute_fingerprint,
    desired_fence_lines as _desired_fence_lines,
    detect_key_expr,
    detect_shell_rc,
    estimate_cost_usd,
    load_catalog,
    pull_latest,
    read_host_profiles,
    reconcile_models,
    reconcile_shell_rc,
    render_workflow_env,
    resolve_active_skill_paths,
    sync_host,
    sync_lock as _sync_lock,
    uninstall_host,
)
from host_sync.doctor import diagnose, format_report  # noqa: E402
from host_sync.packages import installed_workflow_roots  # noqa: E402
import agentfs  # noqa: E402


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Idempotently sync h2-workflow host setup.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--apply", action="store_true", help="Apply updates idempotently (default)")
    mode_group.add_argument("--check", action="store_true", help="Dry-run; report pending changes only")
    parser.add_argument("--uninstall", action="store_true", help="Remove the shell fence, workflow-env.sh, CLI hooks, and managed symlinks (add --check to preview)")
    parser.add_argument("--pull", action="store_true", help="Pull latest h2-workflow before applying")
    parser.add_argument("--repo-dir", type=pathlib.Path, default=None)
    parser.add_argument("--home", type=pathlib.Path, default=None)
    parser.add_argument("--pi-agent-dir", type=pathlib.Path, default=None)
    parser.add_argument("--shell-rc", type=pathlib.Path, default=None)
    parser.add_argument("--key-mode", choices=["auto", "keychain", "secret-tool", "env"], default="auto")
    parser.add_argument("--profile", default=None, help="Comma-separated host skill profiles (e.g. work, private, work,private, none)")
    parser.add_argument("--write-static-models", action="store_true", help="Write managed providers into models.json instead of relying on kiro-provider.ts")
    parser.add_argument("--skip-models", action="store_true")
    parser.add_argument("--skip-env", action="store_true")
    parser.add_argument("--skip-shell-rc", action="store_true")
    parser.add_argument("--skip-hooks", action="store_true")
    parser.add_argument("--skip-packages", action="store_true")
    parser.add_argument("--no-install-packages", action="store_true")
    parser.add_argument("--with-rules", action="store_true")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary")
    parser.add_argument("--doctor", action="store_true", help="List optional tools the hooks need that this host lacks; exit 1 if any")
    args = parser.parse_args(argv)

    explicit_repo = args.repo_dir is not None
    args.repo_dir = args.repo_dir or pathlib.Path(__file__).resolve().parent.parent
    agent_dir = args.pi_agent_dir or agentfs.agent_dir(args.home)
    roots = installed_workflow_roots(agent_dir, args.home)
    def same_root(root):
        try:
            return os.path.samefile(args.repo_dir, root)
        except OSError:
            return args.repo_dir.resolve() == root.resolve()
    if not explicit_repo and roots and not any(same_root(root) for root in roots):
        msg = (f'this checkout ({args.repo_dir.resolve()}) is not the installed h2-workflow package ({roots[0]}); '
               f'run {roots[0]}/scripts/update-all.sh or pass --repo-dir explicitly')
        if not args.check and not args.doctor and not args.uninstall:
            print(msg, file=sys.stderr)
            return 2
        print(f'[sync-host] WARN: {msg}', file=sys.stderr)

    if args.doctor:
        checks = diagnose(agent_dir=agent_dir)
        if args.json:
            print(json.dumps([c.__dict__ for c in checks], indent=2))
        else:
            print(format_report(checks))
        return 0 if all(c.ok for c in checks) else 1

    if args.uninstall:
        conflicting = [
            flag for flag, on in (
                ("--pull", args.pull), ("--profile", args.profile is not None), ("--with-rules", args.with_rules),
                ("--skip-models", args.skip_models), ("--skip-env", args.skip_env), ("--skip-shell-rc", args.skip_shell_rc),
                ("--skip-hooks", args.skip_hooks), ("--skip-packages", args.skip_packages),
                ("--write-static-models", args.write_static_models), ("--no-install-packages", args.no_install_packages),
            ) if on
        ]
        if conflicting:
            parser.error(f"--uninstall cannot be combined with {', '.join(conflicting)}")
        res = uninstall_host(
            repo_dir=args.repo_dir,
            home_dir=args.home,
            pi_agent_dir=args.pi_agent_dir,
            shell_rc=args.shell_rc,
            apply=not args.check,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            verb = "Would remove" if args.check else "Removed"
            print(f"[sync-host] {verb}: {', '.join(res['changed']) or 'nothing (already clean)'}")
            for k in res["kept"]:
                print(f"[sync-host] Kept: {k}")
            for w in res["warnings"]:
                print(f"[sync-host] WARN: {w}", file=sys.stderr)
        return 1 if res["warnings"] else 0

    pull_info: Optional[dict[str, Any]] = None
    if args.pull:
        ok, msg = pull_latest(args.repo_dir)
        pull_info = {"ok": ok, "message": msg}

    profiles_list: Optional[list[str]] = None
    if args.profile is not None:
        profiles_list = [p.strip() for p in args.profile.split(",") if p.strip()]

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
        write_static_models=args.write_static_models,
        profiles=profiles_list,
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
        if res.get("activeProfiles"):
            print(f"[sync-host] Active profiles: common, {', '.join(res['activeProfiles'])}")
        else:
            print("[sync-host] Active profiles: common")
        for w in res["warnings"]:
            print(f"[sync-host] WARN: {w}", file=sys.stderr)
        if not args.check and res["needsReload"]:
            print("[sync-host] Run /reload inside Pi (or restart Pi) to apply model/package changes.")
        if not args.check and res["needsNewShell"]:
            print("[sync-host] Open a new shell (or source your shell rc) for standalone CLI env updates.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
