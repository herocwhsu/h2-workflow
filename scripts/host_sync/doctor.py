"""`sync-host.py --doctor`: which optional tools the hooks and agents rely on are missing on this host."""

from __future__ import annotations

import pathlib
import shutil
import sys
from dataclasses import dataclass
from typing import Callable, Optional

# Tool, what uses it, and what happens without it.
TOOLS: tuple[tuple[str, str, str], ...] = (
    ("gitleaks", "hooks/secret-scan.sh", "secret scan skipped"),
    ("osv-scanner", "hooks/secret-scan.sh", "npm dependency scan skipped"),
    ("semgrep", "hooks/semgrep-runner.sh (Pi gate, Stop hook)", "SAST skipped"),
    ("shellcheck", "hooks/sh-check.sh", "shell lint skipped"),
    ("node", "Pi, scripts/test_ts_units.py", "TypeScript unit tests skipped"),
    ("tsc", "scripts/test_ts_units.py typecheck", "typecheck skipped (npm i --no-save typescript@5)"),
)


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
) -> list[Check]:
    def find(name: str) -> Optional[str]:
        # The typecheck also uses a tsc installed into this checkout.
        local = repo_dir / "node_modules" / ".bin" / name
        return which(name) or (str(local) if name == "tsc" and local.exists() else None)

    checks = [Check(name, find(name) is not None, needed_by, find(name) or effect) for name, needed_by, effect in TOOLS]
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
