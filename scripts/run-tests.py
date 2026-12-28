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

# Longest modules first so 3-4 workers do not end with a long single-module tail.
_HEAVY_MODULES = (
    "test_hook_config",
    "test_semgrep_runner",
    "test_global_hooks",
    "test_ts_units",
    "test_update_all",
    "test_credstore",
)

_RUNNER_CODE = """\
import json, os, sys, unittest
module, out_path, target_nice = sys.argv[1], sys.argv[2], int(sys.argv[3])
if target_nice > 0 and hasattr(os, "nice"):
    try:
        delta = target_nice - os.nice(0)
        if delta > 0:
            os.nice(delta)
    except OSError:
        pass
suite = unittest.defaultTestLoader.loadTestsFromName(module)
res = unittest.TextTestRunner(verbosity=2).run(suite)
with open(out_path, "w", encoding="utf-8") as f:
    json.dump({"ran": res.testsRun, "skipped": [r for _, r in res.skipped], "ok": res.wasSuccessful()}, f)
sys.exit(0 if res.wasSuccessful() else 1)
"""


def _is_ci(env: dict[str, str]) -> bool:
    return env.get("CI", "").strip().lower() in ("1", "true", "yes")


def _load_host_local(env: dict[str, str]) -> dict:
    agent_dir = pathlib.Path(env.get("PI_CODING_AGENT_DIR") or pathlib.Path.home() / ".pi" / "agent")
    path = agent_dir / "host-local.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeError, ValueError):
        return {}


def resolve_workers(
    module_count: int,
    *,
    env: dict[str, str],
    host_config: dict,
    cpu_count: int | None = None,
) -> tuple[int, str, list[str]]:
    """Resolve worker concurrency: H2_TEST_WORKERS > host-local.json tests.maxWorkers > CI/local default."""
    warnings: list[str] = []
    cpus = max(1, cpu_count if cpu_count is not None else (os.cpu_count() or 2))
    raw_env = env.get("H2_TEST_WORKERS")
    if raw_env is not None and raw_env != "":
        try:
            val = int(raw_env.strip())
            if val < 1:
                raise ValueError("must be >= 1")
        except ValueError as exc:
            raise ValueError(f"invalid H2_TEST_WORKERS={raw_env!r}: must be a positive integer") from exc
        return max(1, min(module_count, val)), "env", warnings

    if "tests" in host_config:
        tests_cfg = host_config["tests"]
        if not isinstance(tests_cfg, dict):
            warnings.append("host-local.json: 'tests' must be an object; ignoring")
        elif "maxWorkers" in tests_cfg:
            raw = tests_cfg["maxWorkers"]
            if type(raw) is int and raw >= 1:
                return max(1, min(module_count, raw)), "host-local.json", warnings
            warnings.append(f"host-local.json: invalid tests.maxWorkers={raw!r}; using default")

    if _is_ci(env):
        default = cpus
        source = "ci"
    else:
        default = max(2, cpus - 2)
        source = "default"
    return max(1, min(module_count, default)), source, warnings


def resolve_nice(*, env: dict[str, str], host_config: dict) -> tuple[int, list[str]]:
    """Resolve child process target niceness (0..19): H2_TEST_NICE > host-local.json tests.nice > CI(0)/local(10)."""
    warnings: list[str] = []
    raw_env = env.get("H2_TEST_NICE")
    if raw_env is not None and raw_env != "":
        try:
            val = int(raw_env.strip())
            if not (0 <= val <= 19):
                raise ValueError("out of range")
        except ValueError as exc:
            raise ValueError(f"invalid H2_TEST_NICE={raw_env!r}: must be an integer 0..19") from exc
        return val, warnings

    tests_cfg = host_config.get("tests")
    if isinstance(tests_cfg, dict) and "nice" in tests_cfg:
        raw = tests_cfg["nice"]
        if type(raw) is int and 0 <= raw <= 19:
            return raw, warnings
        warnings.append(f"host-local.json: invalid tests.nice={raw!r}; using default")

    return (0 if _is_ci(env) else 10), warnings


def _order_modules(modules: list[str]) -> list[str]:
    rank = {name: i for i, name in enumerate(_HEAVY_MODULES)}
    return sorted(modules, key=lambda m: (rank.get(m, len(_HEAVY_MODULES)), m))


def _is_strict_forbidden_skip(reason: str) -> bool:
    low = reason.lower()
    return "tsc not found" in low or "node not installed" in low or ("pi" in low and "node_modules" in low)


def run(
    module: str, cwd: pathlib.Path = SCRIPTS, env: dict[str, str] | None = None, nice: int = 0
) -> tuple[str, int, str, float, dict | None]:
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        report_path = pathlib.Path(tmp) / "report.json"
        res = subprocess.run(
            [sys.executable, "-c", _RUNNER_CODE, module, str(report_path), str(nice)],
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
    host_config = _load_host_local(env)
    try:
        workers, source, w_warns = resolve_workers(len(modules), env=env, host_config=host_config)
        nice, n_warns = resolve_nice(env=env, host_config=host_config)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for w in (*w_warns, *n_warns):
        print(f"warning: {w}", file=sys.stderr)
    effective_nice = max(nice, os.nice(0)) if hasattr(os, "nice") else nice
    print(f"Running {len(modules)} test module(s) (workers={workers}, nice={effective_nice}, source={source})")
    ordered = _order_modules(modules)
    failed: list[tuple[str, str]] = []
    total = 0
    skip_reasons: collections.Counter[str] = collections.Counter()
    strict_bad: set[str] = set()
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        futs = [pool.submit(run, m, cwd=target_dir, env=env, nice=nice) for m in ordered]
        for fut in concurrent.futures.as_completed(futs):
            module, code, output, secs, report = fut.result()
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
