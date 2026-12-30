"""`sync-host.py --doctor`: which optional tools the hooks and agents rely on are missing on this host."""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, Optional

import agentfs
import host_local

from .packages import installed_workflow_roots

# Tool, what uses it, and what happens without it.
TOOLS: tuple[tuple[str, str, str], ...] = (
    ("gitleaks", "hooks/secret-scan.sh", "secret scan skipped"),
    ("osv-scanner", "hooks/secret-scan.sh", "npm dependency scan skipped"),
    ("semgrep", "hooks/semgrep-runner.sh (Pi gate, Stop hook)", "SAST skipped"),
    ("shellcheck", "hooks/sh-check.sh", "shell lint skipped"),
    ("node", "Pi, scripts/test_ts_units.py", "Pi extensions and TypeScript unit tests unavailable"),
    ("tsc", "scripts/test_ts_units.py typecheck", "typecheck skipped (npm i --no-save typescript@5)"),
)


NODE_MIN_MAJOR = 24


def probe_node_version() -> Optional[tuple[int, ...]]:
    try:
        out = subprocess.run(["node", "--version"], text=True, capture_output=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"v(\d+)\.(\d+)\.(\d+)", out.strip())
    return tuple(int(g) for g in m.groups()) if m else None


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    needed_by: str
    detail: str
    severity: str = ""


REPO_DIR = pathlib.Path(__file__).resolve().parents[2]


def diagnose(
    which: Callable[[str], Optional[str]] = shutil.which,
    platform: str = sys.platform,
    repo_dir: pathlib.Path = REPO_DIR,
    node_version: Callable[[], Optional[tuple[int, ...]]] = probe_node_version,
    agent_dir: Optional[pathlib.Path] = None,
) -> list[Check]:
    def find(name: str) -> Optional[str]:
        # The typecheck also uses a tsc installed into this checkout.
        local = repo_dir / "node_modules" / ".bin" / name
        return which(name) or (str(local) if name == "tsc" and local.exists() else None)

    checks = [Check(name, find(name) is not None, needed_by, find(name) or effect) for name, needed_by, effect in TOOLS]
    node = next(c for c in checks if c.name == "node")
    if node.ok:
        version = node_version()
        if version is None or version[0] < NODE_MIN_MAJOR:
            shown = "v" + ".".join(map(str, version)) if version else "unknown version"
            checks[checks.index(node)] = Check(
                "node", False, node.needed_by,
                f"{shown}; Node {NODE_MIN_MAJOR}+ needed (extensions/lib/langfuse.ts uses regex modifiers)")
    if platform != "darwin":
        sandbox = Check("sandbox", False, "read-only reviewers, outside_agent allowExec",
                        "needs macOS sandbox-exec; reviewers run without bash and allowExec is refused")
    else:
        found = which("sandbox-exec")
        sandbox = Check("sandbox", found is not None, "read-only reviewers, outside_agent allowExec",
                        found or "sandbox-exec not found; reviewers run without bash")
    agent_dir = agent_dir or agentfs.agent_dir()
    config_path = agent_dir / 'host-local.json'
    config_parsed = True
    try:
        config = json.loads(config_path.read_text(encoding='utf-8'))
        if not isinstance(config, dict):
            raise ValueError('expected an object')
        version = config.get('schemaVersion')
        if version == 2:
            config_check = Check('host-local', True, 'host-local.json', 'host-local.json parsed; schemaVersion=2')
        elif version in (None, 1):
            config_check = Check('host-local', True, 'host-local.json', 'host-local.json v1; run: outside-agent.sh init --migrate', 'WARN')
        else:
            config_check = Check('host-local', False, 'host-local.json', f'host-local.json unknown schemaVersion={version}', 'FAIL')
    except FileNotFoundError:
        config = {}
        config_check = Check('host-local', True, 'host-local.json', 'host-local.json absent; using legacy defaults')
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        config = {}
        config_parsed = False
        config_check = Check('host-local', False, 'host-local.json', f'host-local.json parse error: {exc}', 'FAIL')
    from outside_agents.catalog import KINDS, resolve_agent
    from outside_agents.scopes import load_scopes
    outside = config.get('outsideAgents')
    if 'outsideAgents' in config and (not isinstance(outside, list) or any(not isinstance(n, str) or resolve_agent(n) not in KINDS for n in outside)):
        config_check = Check('host-local', False, 'host-local.json', 'outsideAgents must be a list of known agent names', 'FAIL')
    harnesses = config.get('harnesses')
    if config_check.ok and isinstance(harnesses, dict) and any(not isinstance(v, bool) for v in harnesses.values()):
        config_check = Check('host-local', True, 'host-local.json', 'harnesses contains non-boolean values; ignored', 'WARN')
    loaded_scopes = load_scopes(agent_dir)
    if loaded_scopes.error is not None:
        scope_msg = loaded_scopes.detail or loaded_scopes.error
        if not loaded_scopes.configured and config_parsed:
            scopes_check = Check('outsideAgentScopes', True, 'host-local.json', f'{scope_msg} (outside-agent.sh run fails closed)', 'WARN')
        else:
            scopes_check = Check('outsideAgentScopes', False, 'host-local.json', scope_msg, 'FAIL')
    elif loaded_scopes.warnings:
        scopes_check = Check('outsideAgentScopes', True, 'host-local.json', '; '.join(loaded_scopes.warnings), 'WARN')
    else:
        scopes_check = Check('outsideAgentScopes', True, 'host-local.json', f'{len(loaded_scopes.rules)} repo scope(s) configured')
    source = 'host-local.json' if 'outsideAgents' in config else 'outside-agents.conf (legacy)'
    mode = host_local.kiro_mode(agent_dir)
    roots = installed_workflow_roots(agent_dir)
    duplicate = len(roots) > 1
    extra = [config_check, scopes_check, Check('outsideAgents', True, '', source), Check('kiro mode', True, '', mode),
             Check('packages', not duplicate, 'settings.json', 'duplicate h2-workflow package entries' if duplicate else 'no duplicate h2-workflow entries', 'FAIL' if duplicate else '')]
    try:
        state = json.loads((agent_dir / 'h2-workflow-sync-state.json').read_text(encoding='utf-8'))
        state_repo = state.get('repoDir')
        if roots and isinstance(state_repo, str) and pathlib.Path(state_repo).resolve() != roots[0]:
            extra.append(Check('sync-state', True, '', f'repoDir {state_repo} differs from installed package {roots[0]}', 'WARN'))
    except (OSError, ValueError, AttributeError):
        pass
    return [*checks, sandbox, *extra]


def format_report(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    lines = [
        f"{c.severity or ('ok' if c.ok else 'MISSING'):<8} {c.name:<{width}}  {c.detail}" + ("" if c.ok else f"  [{c.needed_by}]")
        for c in checks
    ]
    return "\n".join(lines)
