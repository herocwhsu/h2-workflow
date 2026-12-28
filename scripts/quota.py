#!/usr/bin/env python3
"""Read-only quota sources and an atomic local snapshot."""
from __future__ import annotations

import argparse
import fcntl
import json
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path

import agentfs
import limits


def parse_agy_usage(text):
    result = {}
    for line in text.splitlines():
        fields = line.split('\t')
        if len(fields) < 3:
            continue
        label = fields[1].lower()
        window = 'weekly' if 'weekly' in label else '5h' if 'five hour' in label else None
        if not window:
            continue
        name = fields[0].lower()
        group = 'antigravity-gemini' if 'gemini' in name else 'antigravity-claude' if 'claude' in name and 'gpt' in name else None
        try:
            remaining = float(fields[2].strip().removesuffix('%'))
        except ValueError:
            continue
        if group and 0 <= remaining <= 100:
            result.setdefault(group, {})[window] = {'usedRatio': round(1 - remaining / 100, 10), 'resetsAt': fields[3].strip() or None if len(fields) > 3 else None}
    return result


def prev_band_for(prev, now):
    if not isinstance(prev, dict) or type(prev.get('band')) is not int or prev['band'] not in (0, 1, 2):
        return 0
    reset = parse_time(prev.get('resetsAt'))
    if not reset and isinstance(prev.get('windows'), dict) and prev.get('window') in prev['windows']:
        row = prev['windows'][prev['window']]
        if isinstance(row, dict):
            reset = parse_time(row.get('resetsAt'))
    return 0 if reset and reset <= now else prev['band']


def band_for(ratio, prev_band, policy):
    if ratio is None:
        return 0
    band = 2 if ratio >= policy['reserveCap'] else 1 if ratio >= policy['softCap'] else 0
    threshold = Decimal(str(policy['softCap'])) - Decimal(str(policy['recoveryMargin']))
    return max(1, band) if prev_band >= 1 and Decimal(str(ratio)) >= threshold else band


def bucket_for(ratio, policy):
    return 5 if ratio is None else max(0, min(9, int((Decimal(str(ratio)) / Decimal(str(policy['bucket']))).to_integral_value(rounding=ROUND_FLOOR))))


def parse_time(value):
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return dt if dt.tzinfo else None
    except (ValueError, TypeError, AttributeError):
        return None


def claude_estimate(burn, budget, calibration, burn_since_calibration, now):
    if isinstance(calibration, dict):
        at = parse_time(calibration.get('at'))
        ratio = calibration.get('usedRatio')
        if at and now - timedelta(days=7) < at <= now and isinstance(ratio, (int, float)):
            return ratio + burn_since_calibration / budget
    return burn / budget


def codex_weekly(codex_dir):
    from cli_sync.parsers.codex import latest_rate_limits_with_timestamp

    now = datetime.now(timezone.utc)
    files = []
    for path in (codex_dir / 'sessions').rglob('*.jsonl'):
        try:
            mtime = path.stat().st_mtime
            if mtime >= (now - timedelta(days=8)).timestamp():
                files.append((mtime, path))
        except OSError:
            continue
    for _, path in sorted(files, reverse=True)[:50]:
        try:
            data, at = latest_rate_limits_with_timestamp(path)
            windows = {}
            for key, name in (('primary', '5h'), ('secondary', 'weekly')):
                try:
                    row = (data or {}).get(key) or {}
                    ratio = float(row['used_percent']) / 100
                    reset = row.get('resets_at')
                    reset = datetime.fromtimestamp(float(reset), timezone.utc) if reset is not None else None
                    if 0 <= ratio <= 1 and (reset is None or reset > now):
                        windows[name] = {'usedRatio': ratio, 'resetsAt': reset.isoformat() if reset else None}
                except (ValueError, TypeError, KeyError, OverflowError, OSError):
                    continue
            entry = server_entry(windows, at, now)
            if entry:
                return entry
        except (OSError, ValueError, TypeError, KeyError, OverflowError, AttributeError):
            continue
    return None


def recent_rows(paths, now):
    for path in paths:
        try:
            if path.stat().st_mtime < (now - timedelta(days=8)).timestamp():
                continue
            with path.open(encoding='utf-8') as f:
                for line in f:
                    try:
                        row = json.loads(line)
                        if isinstance(row, dict):
                            yield row
                    except ValueError:
                        continue
        except (OSError, UnicodeError):
            continue


def claude_burn(agent, home, now, since=None):
    from host_sync.catalog import estimate_cost_usd

    total = after = 0.0
    messages = {}
    def add(ts, cost):
        nonlocal total, after
        at = parse_time(ts)
        if at and now - timedelta(days=7) <= at <= now:
            try:
                amount = float(cost)
            except (TypeError, ValueError):
                return
            total += amount
            if since and at > since:
                after += amount
    for row in recent_rows((agent / 'sessions').rglob('*.jsonl'), now):
        msg = row.get('message') or {}
        if isinstance(msg, dict) and msg.get('role') == 'assistant' and msg.get('provider') == 'anthropic':
            add(row.get('timestamp'), ((msg.get('usage') or {}).get('cost') or {}).get('total'))
    for row in recent_rows([agent / 'state' / 'usage-ledger.jsonl', agent / 'state' / 'usage-ledger.jsonl.1'], now):
        if row.get('provider') == 'anthropic':
            add(row.get('ts'), row.get('costUsd'))
    for row in recent_rows((home / '.claude' / 'projects').rglob('*.jsonl'), now):
        msg = row.get('message') or {}
        if row.get('type') != 'assistant' or not isinstance(msg, dict):
            continue
        at = parse_time(row.get('timestamp'))
        if not at or not now - timedelta(days=7) <= at <= now:
            continue
        usage = msg.get('usage') or {}
        try:
            tokens = [int(usage.get(key) or 0) for key in ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')]
        except (TypeError, ValueError, AttributeError):
            continue
        ident = msg.get('id')
        if ident and ident in messages:
            old = messages[ident]
            old[2] = [max(a, b) for a, b in zip(old[2], tokens)]
        else:
            key = ident if ident else object()
            messages[key] = [row.get('timestamp'), msg.get('model') or '', tokens]
    for ts, model, tokens in messages.values():
        add(ts, estimate_cost_usd(model, *tokens))
    return total, after


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def server_entry(windows, at, now):
    if not isinstance(windows, dict):
        return None
    valid = {}
    for name in ('5h', 'weekly'):
        row = windows.get(name)
        if not isinstance(row, dict):
            continue
        ratio = row.get('usedRatio')
        reset = row.get('resetsAt')
        parsed = parse_time(reset) if reset else None
        if type(ratio) not in (int, float) or not 0 <= ratio <= 1 or (reset and not parsed) or (parsed and parsed <= now):
            continue
        valid[name] = {'usedRatio': ratio, 'resetsAt': reset}
    if not valid:
        return None
    window = max(valid, key=lambda name: valid[name]['usedRatio'])
    return {**valid[window], 'window': window, 'windows': valid, 'source': 'server', 'at': at}


def overlay_observed(groups, agent, now, policy, server_at=None):
    server_at = server_at or {}
    for name in ('claude-sub', 'chatgpt-sub'):
        old = groups.get(name)
        row = read_json(agent / 'state' / f'quota-observed-{name}.json')
        if not isinstance(old, dict) or not row:
            continue
        at = parse_time(row.get('at'))
        if not at or at > now or (name == 'claude-sub' and at <= now - timedelta(days=1)):
            continue
        old_at = parse_time(old.get('at')) if old.get('source') == 'server' else None
        cutoff = server_at.get(name)
        if old_at and (not cutoff or old_at > cutoff):
            cutoff = old_at
        if cutoff and at <= cutoff:
            continue
        entry = server_entry(row.get('windows'), row.get('at'), now)
        if entry:
            prev = old.get('band', 0)
            entry['band'] = band_for(entry['usedRatio'], prev if type(prev) is int and prev in (0, 1, 2) else 0, policy)
            entry['bucket'] = bucket_for(entry['usedRatio'], policy)
            groups[name] = entry


def apply_cached_overlay(groups, agent, now, policy):
    server_at = {}
    for name, old in list(groups.items()):
        if isinstance(old, dict) and old.get('source') == 'server':
            at = parse_time(old.get('at'))
            if at:
                server_at[name] = at
            if isinstance(old.get('windows'), dict):
                entry = server_entry(old['windows'], old.get('at'), now)
                if name == 'claude-sub' and (not at or at <= now - timedelta(days=1)):
                    entry = None
                if not entry and isinstance(old.get('estimate'), dict):
                    entry = old['estimate']
                if entry:
                    if isinstance(old.get('estimate'), dict) and entry.get('source') == 'server':
                        entry['estimate'] = old['estimate']
                    entry['band'] = band_for(entry['usedRatio'], prev_band_for(old, now), policy)
                    entry['bucket'] = bucket_for(entry['usedRatio'], policy)
                    groups[name] = entry
                else:
                    groups[name] = {'usedRatio': None, 'source': 'none', 'at': None, 'resetsAt': None, 'band': 0, 'bucket': 5}
    overlay_observed(groups, agent, now, policy, server_at)


def cached_groups():
    agent = agentfs.agent_dir()
    groups = read_json(agent / 'state' / 'quota-snapshot.json').get('groups')
    if not isinstance(groups, dict):
        return {}
    policy = limits.load_catalog().get('quotaPolicy') or read_json(Path(__file__).resolve().parent.parent / 'catalog.json').get('quotaPolicy')
    if policy:
        apply_cached_overlay(groups, agent, datetime.now(timezone.utc), policy)
    return groups


def run_agy():
    try:
        return subprocess.run(['agy', 'usage'], capture_output=True, text=True, timeout=20, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return ''


def snapshot(refresh=False, agent=None, home=None, agy_runner=run_agy, now=None, min_refresh_interval_s=0):
    home = home or Path.home()
    agent = agent or agentfs.agent_dir(home)
    path = agent / 'state' / 'quota-snapshot.json'
    previous = read_json(path)
    if previous and not refresh:
        return previous
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + '.lock'), 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = read_json(path)
        cur_now = now or datetime.now(timezone.utc)
        if previous and not refresh:
            return previous
        if refresh and previous and min_refresh_interval_s > 0:
            prev_at = parse_time(previous.get('computedAt'))
            if prev_at is not None and 0 <= (cur_now - prev_at).total_seconds() < min_refresh_interval_s:
                prev_groups = previous.get('groups')
                if isinstance(prev_groups, dict):
                    policy = limits.load_catalog().get('quotaPolicy')
                    if policy:
                        groups = dict(prev_groups)
                        apply_cached_overlay(groups, agent, cur_now, policy)
                        return {**previous, 'groups': groups}
                return previous
        stamp = cur_now.isoformat()
        catalog = limits.load_catalog()
        policy = catalog['quotaPolicy']
        groups = {name: {'usedRatio': None, 'source': 'none', 'at': None, 'resetsAt': None} for name in catalog.get('quotaGroups', {})}
        for name, windows in parse_agy_usage(agy_runner()).items():
            entry = server_entry(windows, stamp, cur_now)
            if name in groups and entry:
                groups[name] = entry
        codex = codex_weekly(home / '.codex')
        if codex and 'chatgpt-sub' in groups:
            groups['chatgpt-sub'] = codex
        local = (read_json(agent / 'host-local.json').get('quota') or {}).get('claude-sub') or {}
        budget = local.get('weeklyBudgetUsd')
        if type(budget) not in (int, float) or not 0 < budget < float('inf'):
            budget = policy['estimates']['claude-sub']['weeklyBudgetUsd']
        calibration = local.get('calibration')
        since = parse_time(calibration.get('at')) if isinstance(calibration, dict) else None
        burn, after = claude_burn(agent, home, cur_now, since)
        if 'claude-sub' in groups:
            ratio = claude_estimate(burn, budget, calibration, after, cur_now)
            groups['claude-sub'] = {'usedRatio': ratio, 'source': 'estimate', 'at': stamp, 'resetsAt': None, 'window': 'weekly', 'windows': {'weekly': {'usedRatio': ratio, 'resetsAt': None}}}
        previous_groups = previous.get('groups')
        if not isinstance(previous_groups, dict):
            previous_groups = {}
        prev_bands = {}
        server_at = {}
        for name, entry in groups.items():
            raw_prev = previous_groups.get(name)
            prev_bands[name] = prev_band_for(raw_prev, cur_now)
            if isinstance(raw_prev, dict) and raw_prev.get('source') == 'server':
                old_at = parse_time(raw_prev.get('at'))
                if old_at:
                    server_at[name] = old_at
            if entry['usedRatio'] is None and isinstance(raw_prev, dict) and type(raw_prev.get('band')) is int and raw_prev['band'] in (0, 1, 2):
                prev = raw_prev
                if prev.get('source') == 'server' and isinstance(prev.get('windows'), dict):
                    remaining = server_entry(prev['windows'], prev.get('at'), cur_now)
                    prev = {**prev, **remaining} if remaining else {}
                if prev and prev.get('usedRatio') is not None:
                    entry.update(prev)
                    entry['stale'] = True
        estimate = groups.get('claude-sub')
        overlay_observed(groups, agent, cur_now, policy, server_at)
        if estimate and groups.get('claude-sub', {}).get('source') == 'server':
            groups['claude-sub']['estimate'] = estimate
        for name, entry in groups.items():
            entry['band'] = band_for(entry['usedRatio'], prev_bands[name], policy)
            entry['bucket'] = bucket_for(entry['usedRatio'], policy)
        result = {'schemaVersion': 1, 'computedAt': stamp, 'groups': groups}
        agentfs.atomic_write_text(path, json.dumps(result, indent=2) + '\n')
        return result


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    command = sub.add_parser('snapshot')
    command.add_argument('--refresh', action='store_true')
    command.add_argument('--min-interval-s', type=float, default=30.0)
    command.add_argument('--json', action='store_true')
    args = parser.parse_args()
    print(json.dumps(snapshot(refresh=args.refresh, min_refresh_interval_s=args.min_interval_s if args.refresh else 0), indent=2))


if __name__ == '__main__':
    main()
