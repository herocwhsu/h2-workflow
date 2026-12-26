#!/usr/bin/env python3
"""Read-only quota sources and an atomic local snapshot."""
from __future__ import annotations

import argparse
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
        if len(fields) < 3 or 'weekly' not in fields[1].lower():
            continue
        name = fields[0].lower()
        group = 'antigravity-gemini' if 'gemini' in name else 'antigravity-claude' if 'claude' in name and 'gpt' in name else None
        try:
            remaining = float(fields[2].strip().removesuffix('%'))
        except ValueError:
            continue
        if group and 0 <= remaining <= 100:
            result[group] = (round(1 - remaining / 100, 10), fields[3].strip() or None if len(fields) > 3 else None)
    return result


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
            weekly = (data or {}).get('secondary') or {}
            ratio = float(weekly['used_percent']) / 100
            reset = weekly.get('resets_at')
            reset = datetime.fromtimestamp(float(reset), timezone.utc) if reset is not None else None
            if reset is not None and reset <= now:
                continue
            return {'usedRatio': ratio, 'source': 'server', 'at': at, 'resetsAt': reset.isoformat() if reset else None}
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


def cached_groups():
    groups = read_json(agentfs.agent_dir() / 'state' / 'quota-snapshot.json').get('groups')
    return groups if isinstance(groups, dict) else {}


def run_agy():
    try:
        return subprocess.run(['agy', 'usage'], capture_output=True, text=True, timeout=20, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return ''


def snapshot(refresh=False, agent=None, home=None, agy_runner=run_agy, now=None):
    home = home or Path.home()
    agent = agent or agentfs.agent_dir(home)
    path = agent / 'state' / 'quota-snapshot.json'
    previous = read_json(path)
    if previous and not refresh:
        return previous
    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat()
    catalog = limits.load_catalog()
    policy = catalog['quotaPolicy']
    groups = {name: {'usedRatio': None, 'source': 'none', 'at': None, 'resetsAt': None} for name in catalog.get('quotaGroups', {})}
    for name, (ratio, reset) in parse_agy_usage(agy_runner()).items():
        if name in groups:
            groups[name] = {'usedRatio': ratio, 'source': 'server', 'at': stamp, 'resetsAt': reset}
    codex = codex_weekly(home / '.codex')
    if codex and 'chatgpt-sub' in groups:
        groups['chatgpt-sub'] = codex
    local = (read_json(agent / 'host-local.json').get('quota') or {}).get('claude-sub') or {}
    budget = local.get('weeklyBudgetUsd')
    if type(budget) not in (int, float) or not 0 < budget < float('inf'):
        budget = policy['estimates']['claude-sub']['weeklyBudgetUsd']
    calibration = local.get('calibration')
    since = parse_time(calibration.get('at')) if isinstance(calibration, dict) else None
    burn, after = claude_burn(agent, home, now, since)
    if 'claude-sub' in groups:
        groups['claude-sub'] = {'usedRatio': claude_estimate(burn, budget, calibration, after, now), 'source': 'estimate', 'at': stamp, 'resetsAt': None}
    previous_groups = previous.get('groups')
    if not isinstance(previous_groups, dict):
        previous_groups = {}
    for name, entry in groups.items():
        prev = previous_groups.get(name)
        if not isinstance(prev, dict) or type(prev.get('band')) is not int or prev['band'] not in (0, 1, 2):
            prev = {}
        if entry['usedRatio'] is None and prev and prev.get('usedRatio') is not None:
            entry.update(prev)
            entry['stale'] = True
        else:
            entry['band'] = band_for(entry['usedRatio'], prev.get('band', 0), policy)
            entry['bucket'] = bucket_for(entry['usedRatio'], policy)
    result = {'schemaVersion': 1, 'computedAt': stamp, 'groups': groups}
    agentfs.atomic_write_text(path, json.dumps(result, indent=2) + '\n')
    return result


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    command = sub.add_parser('snapshot')
    command.add_argument('--refresh', action='store_true')
    command.add_argument('--json', action='store_true')
    args = parser.parse_args()
    print(json.dumps(snapshot(refresh=args.refresh), indent=2))


if __name__ == '__main__':
    main()
