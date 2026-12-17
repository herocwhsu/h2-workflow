"""macOS SBPL write-protect sandbox and git repo-chain helpers for outside_agent & Pi subagents."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

def sandbox_available() -> bool:
    return sys.platform == "darwin" and shutil.which("sandbox-exec") is not None


_GIT_LOCATION_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_NAMESPACE",
    "GIT_CEILING_DIRECTORIES",
)


def _clean_git_env() -> dict[str, str]:
    """Environment for the harness's own git calls: ambient GIT_DIR and friends must not redirect them."""
    return {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_VARS}


def _git(root: str, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", root, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_clean_git_env(),
        )
    except (subprocess.SubprocessError, OSError):
        return None


def _git_path(out: str) -> str:
    """git prints one path and a newline; strip() would also drop spaces that belong to the path."""
    return out[:-1] if out.endswith("\n") else out


def _git_dirs(root: Path) -> list[str]:
    """Real paths of the git dir and common dir; in a linked worktree or submodule they sit outside the root."""
    dirs: list[str] = []
    for flag in ("--absolute-git-dir", "--git-common-dir"):
        r = _git(str(root), "rev-parse", flag)
        if r is not None and r.returncode == 0 and r.stdout.strip():
            raw = _git_path(r.stdout)
            path = Path(raw) if os.path.isabs(raw) else Path(root) / raw
            real = os.path.realpath(path)
            if real not in dirs:
                dirs.append(real)
    return dirs


def _writable_ignored_dirs(root: Path) -> list[str]:
    """Git-ignored directories (build output, caches) that stay writable; never .env* or .git paths."""
    r = _git(str(root), "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", timeout=15)
    if r is None or r.returncode != 0:
        return []
    out = []
    for rel in r.stdout.split("\0"):
        if not rel.endswith("/"):
            continue
        parts = rel.rstrip("/").split("/")
        if any(p.startswith(".env") or p == ".git" for p in parts):
            continue
        out.append(rel.rstrip("/"))
    return out


def _sbpl_quote(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sbpl_regex_escape(path: str) -> str:
    return re.sub(r"([.^$*+?()\[\]{}|\\/])", r"\\\1", path)


def sandbox_profile(root: Path, chain: list[str] | None = None) -> str:
    """macOS profile: the repo is read-only except git-ignored directories; everything else is writable.

    `chain` lists nested repos from the innermost to the outermost. Rules go outer to inner so each
    inner repo's own ignored dirs are writable again and an outer repo that ignores it cannot make
    its tracked files writable. SBPL applies the last matching rule, so the .env*/.git denies and the
    git dirs (in a linked worktree they live outside the root) come last, for every repo in the chain."""
    levels = [os.path.realpath(r) for r in (chain or [str(root)])]
    outer_first = list(reversed(levels))
    rules = ["(version 1)", "(allow default)"]
    for real in outer_first:
        rules.append(f"(deny file-write* (subpath {_sbpl_quote(real)}))")
        for rel in _writable_ignored_dirs(Path(real)):
            target = os.path.join(real, rel)
            if any(target == lv or lv.startswith(target + os.sep) for lv in levels):
                continue
            rules.append(f"(allow file-write* (subpath {_sbpl_quote(target)}))")
    for real in outer_first:
        esc = _sbpl_regex_escape(real)
        rules.append(f'(deny file-write* (regex #"^{esc}/(.*/)?(\\.env[^/]*|\\.git|\\.husky|\\.pi)(/.*)?$"))')
        for gd in _git_dirs(Path(real)):
            rules.append(f"(deny file-write* (subpath {_sbpl_quote(gd)}))")
    for pp in _pi_protected_paths():
        rules.append(f"(deny file-write* (subpath {_sbpl_quote(pp)}))")
    return "".join(rules)


def sandbox_wrap(argv: list[str], root: Path, chain: list[str] | None = None) -> list[str]:
    real = Path(os.path.realpath(root))
    home = Path(os.path.realpath(Path.home()))
    if real == home or real in home.parents:
        # Denying writes under HOME would also block the CLI's own state directories.
        raise ValueError(f"refusing to sandbox {real}: it contains your home directory")
    if '"' in str(real):
        # SBPL's #"..." regex literal has no escape for an embedded quote, so the profile would not parse.
        raise ValueError(f"refusing to sandbox {real}: the path contains a double quote")
    for level in chain or []:
        if '"' in os.path.realpath(level):
            raise ValueError(f"refusing to sandbox {level}: the path contains a double quote")
    return ["sandbox-exec", "-p", sandbox_profile(root, chain), *argv]


def _status_snapshot(root: str | None) -> str | None:
    """Status of one repo. Callers snapshot the innermost repo only: an unrelated sibling or a
    parent that changes concurrently must not fail a run that stayed inside its own checkout."""
    if not root:
        return None
    r = _git(root, "status", "--porcelain=v1", "-uall", "-z")
    if r is None or r.returncode != 0:
        return None
    # status shows only a file's state, so a file that was already dirty could change again unseen.
    # Size and mtime of every listed path catch that.
    stamps = []
    for entry in r.stdout.split("\0"):
        if len(entry) > 3:
            try:
                st = os.lstat(os.path.join(root, entry[3:]))
                stamps.append(f"{entry[3:]}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                stamps.append(f"{entry[3:]}:gone")
    return r.stdout + "\n" + "\n".join(stamps)



def _repo_root(cwd: str | None) -> str | None:
    try:
        target_dir = Path(cwd).resolve() if cwd else Path.cwd().resolve()
        r = subprocess.run(
            ["git", "-C", str(target_dir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=_clean_git_env(),
        )
        if r.returncode == 0 and r.stdout.strip():
            return _git_path(r.stdout)
    except (subprocess.SubprocessError, OSError):
        pass
    return None


def _repo_chain(cwd: str | None) -> list[str]:
    """Repo roots from the innermost around cwd to the outermost: a checkout kept inside another repo
    (siblings under a parent repo, a worktree inside the project) needs every level protected.
    The climb stops below a root that would contain the home directory."""
    root = _repo_root(cwd)
    home = os.path.realpath(Path.home())
    chain: list[str] = []
    while root and (not chain or os.path.realpath(root) != os.path.realpath(chain[-1])):
        real = os.path.realpath(root)
        if real == home or home.startswith(real + os.sep):
            break
        chain.append(root)
        root = _repo_root(str(Path(root).parent))
    return chain


def _outermost_repo_root(cwd: str | None) -> str | None:
    chain = _repo_chain(cwd)
    return chain[-1] if chain else None


def _pi_protected_paths() -> list[str]:
    """Pi config that decides what later agents may do; a sandboxed agent must not rewrite it."""
    base = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")
    paths = [base / name for name in ("agents", "extensions")]
    paths += [Path.home() / ".gitconfig", Path.home() / ".config" / "git"]
    return [os.path.realpath(x) for x in paths]


