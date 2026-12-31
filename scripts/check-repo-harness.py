#!/usr/bin/env python3
"""Check that repos follow h2-workflow: agent-harness.json schema and no retired paths.

Usage: check-repo-harness.py [--list] [repo ...]
With no repos, checks every git repo beside this h2-workflow checkout.
Exit 1 if any repo has an error.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import pathlib
import re
import subprocess
import sys

H2_ROOT = pathlib.Path(__file__).resolve().parent.parent
WORK_SKILLS = H2_ROOT / "skills" / "work"
SEMGREP_RUNNER = H2_ROOT / "hooks" / "semgrep-runner.sh"
HOOKCFG = H2_ROOT / "hooks" / "hookcfg.py"

LEGACY_KEYS = ("harness", "hooks", "skill_packs")
# Repos the default scan skips; naming one on the command line still checks it.
EXCLUDED_REPOS = frozenset({"we-skills"})
RETIRED_PATH_RE = re.compile(r"\.agent-skills-setup|/pi-workflow/")
HISTORY_GLOBS = (
    "PROGRESS.md",
    "CHANGELOG*",
    "docs/archive/*",
    "docs/specs/*",
    "docs/superpowers/*",
)


def sibling_repos() -> list[pathlib.Path]:
    return sorted(
        p for p in H2_ROOT.parent.iterdir()
        if p.is_dir() and p.resolve() != H2_ROOT.resolve() and p.name not in EXCLUDED_REPOS and (p / ".git").exists()
    )


def check_harness(repo: pathlib.Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    infos: list[str] = []
    path = repo / "agent-harness.json"
    if not path.is_file():
        infos.append("no agent-harness.json")
        return errors, infos
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"agent-harness.json: invalid JSON ({exc})"], infos
    if not isinstance(cfg, dict):
        return ["agent-harness.json: not a JSON object"], infos
    for key in LEGACY_KEYS:
        if key in cfg and not (key == "hooks" and isinstance(cfg[key], dict)):
            errors.append(f"agent-harness.json: legacy key '{key}' (agent-skills-setup schema)")
    skills = cfg.get("skills")
    if skills is not None:
        if not isinstance(skills, list):
            errors.append("agent-harness.json: skills must be a list")
        else:
            known = {d.parent.name for d in WORK_SKILLS.glob("*/SKILL.md")}
            for name in skills:
                if name not in known:
                    errors.append(f"agent-harness.json: unknown skill {name!r}")
    if "semgrep" in cfg and not isinstance(cfg["semgrep"], dict):
        errors.append("agent-harness.json: semgrep must be an object")
    elif "semgrep" in cfg:
        res = subprocess.run(
            ["bash", str(SEMGREP_RUNNER), "--dry-run", str(repo)], text=True, capture_output=True,
        )
        if res.returncode != 0:
            detail = (res.stderr.strip() or res.stdout.strip()).splitlines()
            errors.append(f"agent-harness.json: semgrep block rejected: {detail[-1] if detail else res.returncode}")
    if "hooks" in cfg:
        for name in ("checkov", "placeholder", "verify", "secretScan"):
            res = subprocess.run(["python3", str(HOOKCFG), "get", name, str(repo)], text=True, capture_output=True)
            if res.returncode != 0:
                detail = res.stderr.strip().splitlines()
                errors.append(f"agent-harness.json: hooks block rejected: {detail[-1] if detail else res.returncode}")
                break
    return errors, infos


def is_history(rel: str) -> bool:
    return any(fnmatch.fnmatch(rel, g) for g in HISTORY_GLOBS)


def check_retired_paths(repo: pathlib.Path) -> list[str]:
    res = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", "grep", "--no-color", "-z", "-nI", "-E",
         RETIRED_PATH_RE.pattern],
        capture_output=True,
    )
    if res.returncode not in (0, 1):
        return [f"git grep failed: {res.stderr.decode(errors='replace').strip()}"]
    errors = []
    for line in res.stdout.decode(errors="replace").splitlines():
        rel, lineno, text = line.split("\0", 2)
        if not is_history(rel):
            errors.append(f"{rel}:{lineno}: retired path: {text.strip()[:120]}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list", action="store_true", help="print the repos that would be checked")
    parser.add_argument("repos", nargs="*", type=pathlib.Path)
    args = parser.parse_args(argv)
    repos = [r.resolve() for r in args.repos] or sibling_repos()
    if args.list:
        print("\n".join(str(r) for r in repos))
        return 0
    failed = False
    for repo in repos:
        if not (repo / ".git").exists():
            failed = True
            print(f"{repo.name}: FAIL\n  not a git repo: {repo}")
            continue
        errors, infos = check_harness(repo)
        errors += check_retired_paths(repo)
        if errors:
            failed = True
            print(f"{repo.name}: FAIL")
            for e in errors:
                print(f"  {e}")
        else:
            print(f"{repo.name}: ok" + (f" ({'; '.join(infos)})" if infos else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
