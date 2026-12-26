#!/usr/bin/env python3
"""Run every scripts/test_*.py module in its own process, several at once; exit 1 if any fails.

Same tests as `python3 -m unittest discover -s scripts -p 'test_*.py'`, in a fraction of the time:
most of the suite waits on subprocesses (semgrep, git, sandbox-exec, node)."""

from __future__ import annotations

import collections
import concurrent.futures
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

SCRIPTS = pathlib.Path(__file__).resolve().parent

_RUNNER_CODE = """\
import json, sys, unittest
module, out_path = sys.argv[1], sys.argv[2]
suite = unittest.defaultTestLoader.loadTestsFromName(module)
res = unittest.TextTestRunner(verbosity=2).run(suite)
with open(out_path, "w", encoding="utf-8") as f:
    json.dump({"ran": res.testsRun, "skipped": [r for _, r in res.skipped], "ok": res.wasSuccessful()}, f)
sys.exit(0 if res.wasSuccessful() else 1)
"""


def _is_strict_forbidden_skip(reason: str) -> bool:
    low = reason.lower()
    return "tsc not found" in low or "node not installed" in low or ("pi" in low and "node_modules" in low)


def run(
    module: str, cwd: pathlib.Path = SCRIPTS, env: dict[str, str] | None = None
) -> tuple[str, int, str, float, dict | None]:
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        report_path = pathlib.Path(tmp) / "report.json"
        res = subprocess.run(
            [sys.executable, "-c", _RUNNER_CODE, module, str(report_path)],
            cwd=cwd,
            env=env,
            text=True,
            capture_output=True,
        )
        report: dict | None = None
        if report_path.is_file():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except ValueError:
                report = None
    return module, res.returncode, res.stdout + res.stderr, time.monotonic() - start, report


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
        for module, code, output, secs, report in pool.map(lambda m: run(m, cwd=target_dir, env=env), modules):
            if report is None:
                ran_str = "?"
                reasons: list[str] = []
                skipped_count = 0
                module_failed = True
            else:
                ran_count = int(report.get("ran", 0))
                ran_str = str(ran_count)
                total += ran_count
                reasons = [str(r) for r in report.get("skipped", [])]
                skipped_count = len(reasons)
                module_failed = code != 0 or not report.get("ok", False) or (ran_count == 0 and skipped_count == 0)
            module_strict_bad = False
            for r in reasons:
                skip_reasons[r] += 1
                if strict and _is_strict_forbidden_skip(r):
                    strict_bad.add(r)
                    module_strict_bad = True
            status = "ok  " if (not module_failed and not module_strict_bad) else "FAIL"
            print(f"{status} {module} ({ran_str} tests, {skipped_count} skipped, {secs:.1f}s)")
            if module_failed:
                failed.append((module, output))
    for module, output in failed:
        print(f"\n===== {module} =====\n{output.rstrip()}", file=sys.stderr)
    if skip_reasons:
        print("\nSkip summary:")
        for reason, count in sorted(skip_reasons.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  {count}x {reason}")
    if strict_bad:
        print(f"\nstrict mode: forbidden skip(s): {', '.join(sorted(strict_bad))}", file=sys.stderr)
    if not failed and not strict_bad:
        summary = "OK"
    elif failed:
        summary = f"{len(failed)} module(s) FAILED"
    else:
        summary = f"FAILED (strict mode: {len(strict_bad)} forbidden skip(s))"
    print(f"\n{total} tests in {len(modules)} modules: {summary}")
    return 1 if failed or strict_bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
