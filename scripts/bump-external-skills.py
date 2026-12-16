#!/usr/bin/env python3
"""Move each pinned `externalSkills[].ref` in host-config.json to the upstream HEAD commit."""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys
from typing import Callable

SAFE_REPO = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
SHA = re.compile(r"\A[0-9a-f]{40}\Z")


def remote_head(repo: str) -> str:
    out = subprocess.run(
        ["git", "ls-remote", f"https://github.com/{repo}.git", "HEAD"],
        capture_output=True, text=True, timeout=60, check=True,
    ).stdout.split()
    if not out or not SHA.match(out[0]):
        raise ValueError(f"no HEAD commit returned for {repo}")
    return out[0]


def bump(text: str, resolve: Callable[[str], str]) -> tuple[str, list[tuple[str, str, str]]]:
    """Return the new file text and (name, old, new) for every pin that moved."""
    cfg = json.loads(text)
    changes: list[tuple[str, str, str]] = []
    for profile in (cfg.get("profiles") or {}).values():
        for ext in profile.get("externalSkills") or []:
            repo, old = ext.get("repo"), ext.get("ref")
            if not (isinstance(repo, str) and SAFE_REPO.match(repo) and isinstance(old, str)):
                continue
            new = resolve(repo)
            if new != old:
                if text.count(f'"{old}"') != 1:
                    raise ValueError(f"ref {old} must appear exactly once in the config to be rewritten safely")
                text = text.replace(f'"{old}"', f'"{new}"')
                changes.append((ext.get("name", repo), old, new))
    return text, changes


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", default=str(pathlib.Path(__file__).resolve().parent.parent / "host-config.json"))
    p.add_argument("--check", action="store_true", help="only report what would change")
    a = p.parse_args(argv)
    path = pathlib.Path(a.config)
    try:
        new_text, changes = bump(path.read_text(encoding="utf-8"), remote_head)
    except (ValueError, subprocess.SubprocessError, OSError) as e:
        print(f"[bump-external-skills] {e}", file=sys.stderr)
        return 1
    if not changes:
        print("[bump-external-skills] all external skills already at upstream HEAD")
        return 0
    for name, old, new in changes:
        print(f"[bump-external-skills] {name}: {old[:8]} -> {new[:8]}")
    if a.check:
        return 0
    path.write_text(new_text, encoding="utf-8")
    print(f"[bump-external-skills] updated {path}; review with `git diff host-config.json`")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
