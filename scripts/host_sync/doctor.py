"""`sync-host.py --doctor`: which optional tools the hooks and agents rely on are missing on this host."""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, Optional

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


REPO_DIR = pathlib.Path(__file__).resolve().parents[2]


def diagnose(
    which: Callable[[str], Optional[str]] = shutil.which,
    platform: str = sys.platform,
    repo_dir: pathlib.Path = REPO_DIR,
    node_version: Callable[[], Optional[tuple[int, ...]]] = probe_node_version,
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
    return [*checks, sandbox]


def format_report(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    lines = [
        f"{'ok' if c.ok else 'MISSING':<8} {c.name:<{width}}  {c.detail}" + ("" if c.ok else f"  [{c.needed_by}]")
        for c in checks
    ]
    return "\n".join(lines)
