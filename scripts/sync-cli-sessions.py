#!/usr/bin/env python3
"""Incremental, idempotent exporter: Claude Code, Codex CLI, agy & kiro-cli sessions -> Langfuse.

Thin CLI entrypoint backed by `scripts/cli_sync/`. Keeps hook paths and test imports stable.

Usage:
  python3 scripts/sync-cli-sessions.py --since-hours 72
  python3 scripts/sync-cli-sessions.py --agent claude --file /path/to/session.jsonl
  python3 scripts/sync-cli-sessions.py --hook-bg claude   # non-blocking Stop hook
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

_SCRIPTS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import agentfs  # noqa: E402
from cli_sync.adapters import ADAPTERS, AgentAdapter, discover_files, prune_synced_sessions  # noqa: E402,F401
from cli_sync.common import (  # noqa: E402,F401
    BATCH_SIZE,
    HTTP_TIMEOUT_S,
    MAX_CHARS,
    NAMESPACE,
    SECRET_FIELD,
    SECRET_PATTERNS,
    _build_trace_scores,
    _iso_from_dt,
    _iso_now,
    _parse_iso,
    _read_jsonl_rows,
    clip_text,
    det_uuid,
    estimate_cost_usd,
    format_payload,
    format_status_message,
    is_excluded_cwd,
    redact_clip,
    redact_text,
    redact_value,
    redact_window,
)
from cli_sync.otlp import (  # noqa: E402,F401
    _NO_REDIRECT_OPENER,
    _NoRedirectHandler,
    _iso_to_unix_nano,
    _otlp_attr,
    _post_json_batch,
    _to_hex_id,
    build_http_headers,
    chunked,
    events_to_otlp_payload,
    load_langfuse_config,
    post_events,
)
from cli_sync.parsers import (  # noqa: E402,F401
    AgySessionUnreadable,
    parse_agy_session,
    parse_claude_session,
    parse_codex_session,
    parse_kiro_session,
)
from cli_sync.state import (  # noqa: E402,F401
    BACKOFF_BASE_SECS,
    BACKOFF_MAX_SECS,
    _file_signature,
    backoff_delay_secs,
    get_file_entry,
    get_sent_hashes,
    is_backoff_active,
    mark_partial,
    mark_synced,
    needs_sync,
    next_backoff_entry,
    save_state,
    state_path_for_host,
)


def event_content_hash(ev: dict[str, Any]) -> str:
    payload = {"type": ev.get("type"), "body": ev.get("body")}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _parse_prune_days_env(default: str = "30") -> str:
    raw = os.getenv("LANGFUSE_PRUNE_DAYS", default).strip()
    if not raw:
        return default
    try:
        val = float(raw)
        if math.isfinite(val) and val >= 0:
            return raw
    except ValueError:
        pass
    return default


def run_hook_background(agent: str) -> int:
    # Drain stdin so hooks that pipe JSON payloads don't hit SIGPIPE.
    try:
        if not sys.stdin.isatty():
            sys.stdin.read()
    except Exception:
        pass

    prune_days = _parse_prune_days_env("30")
    cmd = [
        sys.executable,
        str(pathlib.Path(__file__).resolve()),
        "--agent",
        agent,
        "--since-hours",
        "168",
        "--prune-days",
        prune_days,
        "--quiet",
    ]

    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass
    if agent == "agy":
        print("{}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Claude Code, Codex CLI, agy & kiro-cli sessions into Langfuse")
    parser.add_argument("--agent", choices=("all", "claude", "codex", "agy", "kiro"), default="all")
    parser.add_argument("--file", help="Sync a single session file (.jsonl, or agy .db)")
    parser.add_argument("--since-hours", type=float, default=24.0, help="Look back N hours (0 = all)")
    parser.add_argument("--force", action="store_true", help="Ignore incremental sync state")
    parser.add_argument("--dry-run", action="store_true", help="Parse and count events without sending")
    parser.add_argument("--capture", choices=("metadata", "sanitized", "full"))
    parser.add_argument("--include-tmp", action="store_true", help="Include sessions whose cwd is under /tmp or OS temp dirs")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument(
        "--prune-days",
        type=float,
        default=0.0,
        help="Delete already-synced local sessions (for --agent) older than N days (0 = disabled)",
    )
    parser.add_argument("--hook-bg", choices=("claude", "codex", "agy", "kiro"), help="Spawn detached background sync from CLI Stop/SessionEnd hook")
    args = parser.parse_args()

    if args.hook_bg:
        return run_hook_background(args.hook_bg)

    if not math.isfinite(args.prune_days) or args.prune_days < 0:
        print(f"invalid --prune-days: {args.prune_days}", file=sys.stderr)
        return 2

    if os.getenv("LANGFUSE_DISABLE") == "1":
        return 0

    cfg = load_langfuse_config()
    if args.capture:
        cfg["capture"] = args.capture

    if not args.dry_run and not (cfg["public_key"].startswith("pk-lf-") and cfg["secret_key"].startswith("sk-lf-")):
        if not args.quiet:
            print("Langfuse credentials not configured (~/.pi/agent/langfuse.env).", file=sys.stderr)
        return 0

    agent_dir = agentfs.agent_dir()
    state_path = state_path_for_host(agent_dir, cfg["host"])

    run_lock_fh = None
    if not args.dry_run:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        run_lock_path = state_path.with_name(state_path.name + ".run.lock")
        try:
            run_lock_fh = open(run_lock_path, "w")
            fcntl.flock(run_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if run_lock_fh is not None:
                run_lock_fh.close()
            return 0
        except OSError:
            if run_lock_fh is not None:
                run_lock_fh.close()
                run_lock_fh = None

    try:
        return _run_sync(args, cfg, state_path)
    finally:
        if run_lock_fh is not None:
            try:
                fcntl.flock(run_lock_fh, fcntl.LOCK_UN)
                run_lock_fh.close()
            except OSError:
                pass


def _run_sync(args: argparse.Namespace, cfg: dict[str, str], state_path: pathlib.Path) -> int:
    state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            state = loaded

    prior_backoff_at: float | None = None
    if isinstance(state.get("_backoff"), dict):
        nr = state["_backoff"].get("next_retry_at")
        if isinstance(nr, (int, float)) and math.isfinite(nr):
            prior_backoff_at = float(nr)

    if not args.force and not args.dry_run:
        active, remaining = is_backoff_active(state)
        if active:
            if args.prune_days > 0:
                pruned = set(prune_synced_sessions(args.agent, state, args.prune_days, dry_run=False))
                if pruned:
                    try:
                        save_state(state_path, {}, deletes=pruned, prune_missing=True)
                    except Exception:
                        pass
            if not args.quiet:
                print(
                    f"[sync-cli-sessions] backoff active after prior failures; "
                    f"next retry in {int(remaining // 60)}m (use --force to override)",
                    file=sys.stderr,
                )
            return 0

    if args.file:
        target = pathlib.Path(args.file).expanduser()
        if args.agent != "all":
            agent = args.agent
        elif target.suffix == ".db":
            agent = "agy"
        elif ".kiro" in str(target):
            agent = "kiro"
        else:
            agent = "codex" if ".codex" in str(target) else "claude"
        items = [(agent, target)] if target.is_file() else []
    else:
        items = discover_files(args.agent, args.since_hours)

    total_files = 0
    total_events = 0
    total_sent = 0
    total_failed = 0
    upload_failed = 0
    synced: dict[str, Any] = {}

    for agent, path in items:
        if not args.force and not needs_sync(path, state):
            continue
        try:
            events = ADAPTERS[agent].parse(path, cfg["capture"])
        except AgySessionUnreadable as exc:
            total_failed += 1
            if not args.quiet:
                print(f"skip {path.name}: {exc} (will retry)", file=sys.stderr)
            continue

        include_tmp = bool(getattr(args, "include_tmp", False))
        excluded_trace_ids: set[str] = set()
        for ev in events:
            if ev.get("type") == "trace-create":
                b = ev.get("body") or {}
                cwd = (b.get("metadata") or {}).get("cwd") if isinstance(b.get("metadata"), dict) else None
                if is_excluded_cwd(cwd, include_tmp=include_tmp):
                    tid = str(b.get("id") or "")
                    if tid:
                        excluded_trace_ids.add(tid)
        if excluded_trace_ids:
            events = [
                ev for ev in events
                if not (
                    (ev.get("type") == "trace-create" and str((ev.get("body") or {}).get("id") or "") in excluded_trace_ids)
                    or str((ev.get("body") or {}).get("traceId") or "") in excluded_trace_ids
                )
            ]

        total_files += 1
        total_events += len(events)
        if args.dry_run:
            if not args.quiet:
                traces_n = sum(1 for e in events if e["type"] == "trace-create")
                print(f"[dry-run] {agent}: {path.name} -> {traces_n} traces, {len(events)} events")
            continue

        if not events:
            mark_synced(path, state)
            if str(path) in state:
                synced[str(path)] = state[str(path)]
            continue

        all_trace_meta: dict[str, dict[str, Any]] = {}
        for ev in events:
            if ev.get("type") == "trace-create":
                b = ev.get("body") or {}
                tid = str(b.get("id") or "")
                if tid:
                    all_trace_meta[tid] = {**all_trace_meta.get(tid, {}), **b}

        ev_hashes = {str(e["id"]): event_content_hash(e) for e in events if e.get("id")}
        existing_sent = {} if args.force else get_sent_hashes(path, state)
        is_otel = cfg.get("api_mode") == "otel"
        pending: list[dict[str, Any]] = []
        for ev in events:
            eid = str(ev.get("id") or "")
            if not eid:
                pending.append(ev)
                continue
            if is_otel and ev.get("type") != "score-create":
                if eid in existing_sent:
                    continue
            else:
                if existing_sent.get(eid) == ev_hashes.get(eid):
                    continue
            pending.append(ev)

        if not pending:
            mark_synced(path, state, sent_hashes=existing_sent)
            if str(path) in state:
                synced[str(path)] = state[str(path)]
            continue

        sent_hashes = dict(existing_sent)

        def _on_batch_sent(batch_ids: list[str], _hashes: dict[str, str] = ev_hashes, _sent: dict[str, str] = sent_hashes) -> None:
            for bid in batch_ids:
                if bid in _hashes:
                    _sent[bid] = _hashes[bid]

        sent, failed = post_events(
            pending,
            cfg,
            trace_meta_override=all_trace_meta,
            on_batch_sent=_on_batch_sent,
        )
        total_sent += sent
        total_failed += failed
        upload_failed += failed
        if failed == 0:
            mark_synced(path, state, sent_hashes=sent_hashes)
            if str(path) in state:
                synced[str(path)] = state[str(path)]
        else:
            if sent_hashes != existing_sent:
                mark_partial(path, state, sent_hashes=sent_hashes)
                synced[str(path)] = state[str(path)]
            # Stop hammering a failing endpoint; backoff will postpone retries.
            break

    if not args.dry_run:
        updates = dict(synced)
        deletes: set[str] = set()
        clear_backoff_matching: float | None = None
        if upload_failed > 0:
            updates["_backoff"] = next_backoff_entry(state)
        elif total_sent > 0 and prior_backoff_at is not None:
            clear_backoff_matching = prior_backoff_at
        if args.prune_days > 0:
            deletes.update(prune_synced_sessions(args.agent, state, args.prune_days, dry_run=False))
        has_missing = any(not k.startswith("_") and not pathlib.Path(k).exists() for k in state)
        if updates or deletes or has_missing or clear_backoff_matching is not None:
            try:
                save_state(
                    state_path,
                    updates,
                    deletes=deletes,
                    prune_missing=True,
                    clear_backoff_matching=clear_backoff_matching,
                )
            except Exception:
                pass
    elif args.prune_days > 0 and not args.quiet:
        would_prune = prune_synced_sessions(args.agent, state, args.prune_days, dry_run=True)
        if would_prune:
            print(f"[dry-run] would prune {len(would_prune)} synced {args.agent} session(s) older than {args.prune_days:g}d")

    if not args.quiet:
        print(
            f"Synced {total_files} file(s): {total_events} events "
            f"(sent={total_sent}, failed={total_failed}, host={cfg['host']})"
        )
    return 0 if total_failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
