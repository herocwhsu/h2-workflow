#!/usr/bin/env python3
"""Reproducible Before/After benchmark for h2-workflow global hooks and skill prompt budget.

Usage:
  python3 scripts/bench-harness.py --out /tmp/before.json
  python3 scripts/bench-harness.py --out /tmp/after.json --compare /tmp/before.json
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import statistics
import subprocess
import tempfile
import time
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _run_timed(cmd: list[str], *, stdin_text: str = "", cwd: pathlib.Path | None = None, env: dict[str, str] | None = None, runs: int = 5) -> dict[str, Any]:
    times_ms: list[float] = []
    last_rc = 0
    for _ in range(runs):
        t0 = time.perf_counter()
        res = subprocess.run(cmd, input=stdin_text, text=True, capture_output=True, cwd=cwd, env=env)
        times_ms.append((time.perf_counter() - t0) * 1000.0)
        last_rc = res.returncode
    return {
        "avg_ms": round(statistics.mean(times_ms), 1),
        "min_ms": round(min(times_ms), 1),
        "max_ms": round(max(times_ms), 1),
        "rc": last_rc,
    }


def _skill_entry_chars(skill_md: pathlib.Path) -> int:
    txt = skill_md.read_text(encoding="utf-8", errors="replace")
    m = re.match(r"^---\n(.*?)\n---", txt, re.S)
    fm = m.group(1) if m else ""
    return len(fm) + len(str(skill_md)) + 90


def _measure_skills(target_repo: pathlib.Path, work_profile_active: bool = True) -> dict[str, Any]:
    common_skills = sorted((REPO_ROOT / "skills" / "common").glob("*/SKILL.md"))
    work_skills = sorted((REPO_ROOT / "skills" / "work").glob("*/SKILL.md"))

    harness_cfg: dict[str, Any] = {}
    harness_path = target_repo / "agent-harness.json"
    if harness_path.is_file():
        try:
            harness_cfg = json.loads(harness_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            harness_cfg = {}

    # Mirror host-sync.ts findRepoHarnessSkills: gate work skills when agent-harness.json exists.
    host_sync_src = (REPO_ROOT / "extensions" / "host-sync.ts").read_text(encoding="utf-8")
    repo_gated = "findRepoHarnessSkills" in host_sync_src

    selected_work: list[pathlib.Path] = []
    if work_profile_active:
        if repo_gated and harness_path.is_file():
            declared = harness_cfg.get("skills")
            if isinstance(declared, list):
                allowed = {str(s).strip() for s in declared}
                selected_work = [p for p in work_skills if p.parent.name in allowed]
            else:
                selected_work = []
        else:
            selected_work = work_skills

    selected = common_skills + selected_work
    chars = sum(_skill_entry_chars(p) for p in selected)
    return {
        "count": len(selected),
        "work_count": len(selected_work),
        "chars": chars,
        "est_tokens": chars // 4,
    }


def _make_git_fixture(tmp: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Create a bare origin + local clone with 1 commit ahead of origin/main and a clean working tree."""
    origin = tmp / "origin.git"
    work = tmp / "repo"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "bench",
        "GIT_AUTHOR_EMAIL": "bench@example.com",
        "GIT_COMMITTER_NAME": "bench",
        "GIT_COMMITTER_EMAIL": "bench@example.com",
    }
    (work / "app.py").write_text("print('hello')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], check=True, env=env)
    subprocess.run(["git", "-C", str(work), "push", "-q", "-u", "origin", "HEAD"], check=True)

    # Make 1 local commit ahead of upstream (working tree stays clean!)
    (work / "app.py").write_text("print('hello world')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "ahead"], check=True, env=env)
    return origin, work


def collect() -> dict[str, Any]:
    hook = str(REPO_ROOT / "hooks" / "global-hook.sh")
    with tempfile.TemporaryDirectory(prefix="h2-bench-") as td:
        tmp = pathlib.Path(td)
        _, work = _make_git_fixture(tmp)

        edit_py_payload = json.dumps({"tool_input": {"file_path": str(work / "app.py")}, "cwd": str(work)})
        edit_py = _run_timed(["bash", hook, "claude", "edit"], stdin_text=edit_py_payload, runs=5)

        (work / "ok.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
        edit_sh_payload = json.dumps({"tool_input": {"file_path": str(work / "ok.sh")}, "cwd": str(work)})
        edit_sh = _run_timed(["bash", hook, "claude", "edit"], stdin_text=edit_sh_payload, runs=3)
        (work / "ok.sh").unlink()

        stop_payload = json.dumps({"cwd": str(work)})
        # Scenario A: branch ahead of upstream, clean working tree (read-only turn!)
        stop_ahead_clean = _run_timed(["bash", hook, "claude", "stop"], stdin_text=stop_payload, runs=3)

        # Scenario B: 1 uncommitted file modified
        (work / "app.py").write_text("print('modified')\n", encoding="utf-8")
        stop_dirty = _run_timed(["bash", hook, "claude", "stop"], stdin_text=stop_payload, runs=3)

    return {
        "skills": {
            "h2-workflow": _measure_skills(REPO_ROOT),
            "kiro-gateway": _measure_skills(pathlib.Path.home() / "Project" / "kiro-gateway"),
            "reseller-simulator": _measure_skills(pathlib.Path.home() / "Project" / "reseller-simulator"),
        },
        "hooks": {
            "edit_non_sh_py": edit_py,
            "edit_sh": edit_sh,
            "stop_ahead_clean_readonly": stop_ahead_clean,
            "stop_1_file_dirty": stop_dirty,
        },
    }


def print_comparison(before: dict[str, Any], after: dict[str, Any]) -> None:
    print("\n=== Before vs After Benchmark ===")
    print("\n[Skills Prompt Budget (h2-workflow managed skills)]")
    for repo in before["skills"]:
        b = before["skills"][repo]
        a = after["skills"][repo]
        delta = a["est_tokens"] - b["est_tokens"]
        pct = (delta / b["est_tokens"] * 100.0) if b["est_tokens"] else 0.0
        print(f"  {repo:20s}: {b['est_tokens']:4d} -> {a['est_tokens']:4d} tok ({delta:+d}, {pct:+.1f}%) [skills {b['count']}->{a['count']}]")

    print("\n[Global Hook Latency (avg ms)]")
    for key in before["hooks"]:
        b = before["hooks"][key]
        a = after["hooks"][key]
        delta = a["avg_ms"] - b["avg_ms"]
        pct = (delta / b["avg_ms"] * 100.0) if b["avg_ms"] else 0.0
        print(f"  {key:26s}: {b['avg_ms']:6.1f}ms -> {a['avg_ms']:6.1f}ms ({delta:+6.1f}ms, {pct:+.1f}%) [rc {b['rc']}->{a['rc']}]")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=pathlib.Path, help="Write JSON snapshot to this path")
    p.add_argument("--compare", type=pathlib.Path, help="Compare against a prior JSON snapshot")
    args = p.parse_args()

    data = collect()
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(data, indent=2))
    if args.compare and args.compare.is_file():
        before = json.loads(args.compare.read_text(encoding="utf-8"))
        print_comparison(before, data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
