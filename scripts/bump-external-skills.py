#!/usr/bin/env python3
"""Move each pinned `externalSkills[].ref` in host-config.json to the upstream HEAD commit."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
from typing import Callable

SAFE_REPO = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
SHA = re.compile(r"\A[0-9a-f]{40}\Z")


def remote_head(repo: str) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    proc = subprocess.run(
        ["git", "ls-remote", f"https://github.com/{repo}.git", "HEAD"],
        capture_output=True, text=True, timeout=60, check=True, env=env,
    )
    out = proc.stdout.split()
    if not out or not SHA.match(out[0]):
        raise ValueError(f"no HEAD commit returned for {repo}")
    return out[0]


def bump(text: str, resolve: Callable[[str], str]) -> tuple[str, list[tuple[str, str, str]]]:
    """Return the new file text and (name, old, new) for every pin that moved."""
    cfg = json.loads(text)
    changes: list[tuple[str, str, str]] = []
    cache: dict[str, str] = {}
    for profile in (cfg.get("profiles") or {}).values():
        for ext in profile.get("externalSkills") or []:
            repo, old = ext.get("repo"), ext.get("ref")
            if not (isinstance(repo, str) and SAFE_REPO.match(repo) and isinstance(old, str)):
                continue
            if repo not in cache:
                cache[repo] = resolve(repo)
            new = cache[repo]
            if new != old:
                ext["ref"] = new
                changes.append((ext.get("name", repo), old, new))
    if not changes:
        return text, []
    return json.dumps(cfg, indent=2) + "\n", changes


def _atomic_write(path: pathlib.Path, content: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", default=str(pathlib.Path(__file__).resolve().parent.parent / "host-config.json"))
    p.add_argument("--check", action="store_true", help="only report what would change")
    a = p.parse_args(argv)
    path = pathlib.Path(a.config)
    try:
        new_text, changes = bump(path.read_text(encoding="utf-8"), remote_head)
        if not changes:
            print("[bump-external-skills] all external skills already at upstream HEAD")
            return 0
        for name, old, new in changes:
            print(f"[bump-external-skills] {name}: {old[:8]} -> {new[:8]}")
        if a.check:
            return 0
        _atomic_write(path, new_text)
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or "").strip() or str(e)
        print(f"[bump-external-skills] {detail}", file=sys.stderr)
        return 1
    except (ValueError, subprocess.SubprocessError, OSError) as e:
        print(f"[bump-external-skills] {e}", file=sys.stderr)
        return 1
    print(f"[bump-external-skills] updated {path}; review with `git diff {path}`")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
