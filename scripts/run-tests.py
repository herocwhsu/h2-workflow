#!/usr/bin/env python3
"""Run every scripts/test_*.py module in its own process, several at once; exit 1 if any fails.

Same tests as `python3 -m unittest discover -s scripts -p 'test_*.py'`, in a fraction of the time:
most of the suite waits on subprocesses (semgrep, git, sandbox-exec, node)."""

from __future__ import annotations

import concurrent.futures
import os
import pathlib
import re
import subprocess
import sys
import time

SCRIPTS = pathlib.Path(__file__).resolve().parent


def run(module: str) -> tuple[str, int, str, float]:
    start = time.monotonic()
    res = subprocess.run([sys.executable, "-m", "unittest", module], cwd=SCRIPTS, text=True, capture_output=True)
    return module, res.returncode, res.stdout + res.stderr, time.monotonic() - start


def main(argv: list[str]) -> int:
    modules = sorted(p.stem for p in SCRIPTS.glob("test_*.py"))
    if argv:
        modules = [m for m in modules if any(a in m for a in argv)]
    workers = min(len(modules), max(2, os.cpu_count() or 2))
    failed, total = [], 0
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for module, code, output, secs in pool.map(run, modules):
            ran = re.search(r"^Ran (\d+) tests?", output, re.M)
            total += int(ran.group(1)) if ran else 0
            print(f"{'ok  ' if code == 0 else 'FAIL'} {module} ({ran.group(1) if ran else '?'} tests, {secs:.1f}s)")
            if code != 0:
                failed.append((module, output))
    for module, output in failed:
        print(f"\n===== {module} =====\n{output.rstrip()}", file=sys.stderr)
    print(f"\n{total} tests in {len(modules)} modules: {'OK' if not failed else f'{len(failed)} module(s) FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
