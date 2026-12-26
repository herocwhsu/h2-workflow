#!/usr/bin/env python3
"""Run every scripts/test_*.py module in its own process, several at once; exit 1 if any fails.

Same tests as `python3 -m unittest discover -s scripts -p 'test_*.py'`, in a fraction of the time:
most of the suite waits on subprocesses (semgrep, git, sandbox-exec, node)."""

from __future__ import annotations

import ast
import collections
import concurrent.futures
import os
import pathlib
import re
import subprocess
import sys
import time

SCRIPTS = pathlib.Path(__file__).resolve().parent


def _parse_skip_reasons(output: str) -> list[str]:
    reasons: list[str] = []
    for raw in re.findall(r"^\s*.*?\.\.\.\s+skipped\s+(.+?)\s*$", output, re.M):
        try:
            val = ast.literal_eval(raw)
            reasons.append(val if isinstance(val, str) else raw)
        except (SyntaxError, ValueError):
            reasons.append(raw.strip("'\""))
    return reasons


def _is_strict_forbidden_skip(reason: str) -> bool:
    low = reason.lower()
    return "tsc not found" in low or ("pi" in low and "node_modules" in low)


def run(module: str, cwd: pathlib.Path = SCRIPTS, env: dict[str, str] | None = None) -> tuple[str, int, str, float]:
    start = time.monotonic()
    res = subprocess.run(
        [sys.executable, "-m", "unittest", "-v", module],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
    )
    return module, res.returncode, res.stdout + res.stderr, time.monotonic() - start


def main(argv: list[str], scripts_dir: pathlib.Path | None = None) -> int:
    strict = "--strict" in argv or os.environ.get("H2_STRICT_TESTS") == "1"
    filters = [a for a in argv if a != "--strict"]
    target_dir = scripts_dir or SCRIPTS
    modules = sorted(p.stem for p in target_dir.glob("test_*.py"))
    if filters:
        modules = [m for m in modules if any(f in m for f in filters)]
    if not modules:
        msg = f"error: no test modules matched filter: {' '.join(filters)}" if filters else f"error: no test_*.py modules found in {target_dir}"
        print(msg, file=sys.stderr)
        return 2
    env = os.environ.copy()
    if strict:
        env["H2_STRICT_TESTS"] = "1"
        env["H2_REQUIRE_TSC"] = "1"
        env["H2_REQUIRE_PI"] = "1"
    workers = min(len(modules), max(2, os.cpu_count() or 2))
    failed: list[tuple[str, str]] = []
    total = 0
    skip_reasons: collections.Counter[str] = collections.Counter()
    strict_bad: set[str] = set()
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for module, code, output, secs in pool.map(lambda m: run(m, cwd=target_dir, env=env), modules):
            ran = re.search(r"^Ran (\d+) tests?", output, re.M)
            total += int(ran.group(1)) if ran else 0
            reasons = _parse_skip_reasons(output)
            skipped_m = re.search(r"\bskipped=(\d+)\b", output)
            skipped_count = int(skipped_m.group(1)) if skipped_m else len(reasons)
            for r in reasons:
                skip_reasons[r] += 1
                if strict and _is_strict_forbidden_skip(r):
                    strict_bad.add(r)
            print(
                f"{'ok  ' if code == 0 else 'FAIL'} {module} "
                f"({ran.group(1) if ran else '?'} tests, {skipped_count} skipped, {secs:.1f}s)"
            )
            if code != 0:
                failed.append((module, output))
    for module, output in failed:
        print(f"\n===== {module} =====\n{output.rstrip()}", file=sys.stderr)
    if skip_reasons:
        print("\nSkip summary:")
        for reason, count in sorted(skip_reasons.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  {count}x {reason}")
    if strict_bad:
        print(f"\nstrict mode: forbidden skip(s): {', '.join(sorted(strict_bad))}", file=sys.stderr)
    print(f"\n{total} tests in {len(modules)} modules: {'OK' if not failed and not strict_bad else f'{len(failed)} module(s) FAILED'}")
    return 1 if failed or strict_bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
