"""macOS SBPL write-protect sandbox and git repo-chain helpers for outside_agent & Pi subagents."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import agentfs

def sandbox_available() -> bool:
    return sys.platform == "darwin" and shutil.which("sandbox-exec") is not None


def _clean_git_env() -> dict[str, str]:
    """Environment for the harness's own git calls: ambient GIT_* vars must not redirect or break them."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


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
    protected, ancestors = _pi_protected_rules()
    for anc in ancestors:
        rules.append(f"(deny file-write* (literal {_sbpl_quote(anc)}))")
    for pp in protected:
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
            top = _git_path(r.stdout)
            real_top = os.path.realpath(top)
            real_target = str(target_dir)
            if real_target == real_top or real_target.startswith(real_top + os.sep):
                return top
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


def _raw_pi_protected_targets() -> list[Path]:
    base = agentfs.agent_dir()
    raw_paths = [
        base / "agents",
        base / "extensions",
        base / "bin",
        base / "host-local.json",
        base / "host-local.json.lock",
        base / "outside-agents.conf",
        base / "trust.json",
        base / "settings.json",
        Path(__file__).resolve().parent.parent,
        Path.home() / ".agent-skills-setup" / "outside-agents.conf",
        Path.home() / ".gitconfig",
        Path.home() / ".config" / "git",
    ]
    bin_dir = base / "bin"
    try:
        if bin_dir.is_dir():
            for child in sorted(bin_dir.iterdir()):
                if child.is_symlink():
                    raw_paths.append(child)
                    try:
                        resolved = child.resolve()
                        if (
                            child.name == "outside-agent"
                            and resolved.name == "outside-agent.sh"
                            and resolved.parent.name == "scripts"
                        ):
                            raw_paths.append(resolved.parent.parent)
                    except (OSError, RuntimeError):
                        pass
    except OSError:
        pass
    override_dir = os.environ.get("OUTSIDE_AGENT_DIR")
    if override_dir:
        raw_paths.append(Path(override_dir) / "outside-agents.conf")
    return raw_paths


def _walk_protected_target(target: Path, protected: list[str], ancestors: list[str]) -> None:
    """Walk path components and every symlink hop (bounded) so intermediate links and targets stay protected."""
    def add_unique(dst: list[str], p: str) -> None:
        if p and p not in dst:
            dst.append(p)

    raw = os.path.abspath(os.path.expanduser(str(target)))
    add_unique(protected, os.path.normpath(raw))

    def walk(path_str: str, hops_left: int) -> None:
        parts = Path(os.path.normpath(path_str)).parts
        if not parts:
            return
        cur = parts[0]
        for i, part in enumerate(parts[1:], start=1):
            is_last = i == len(parts) - 1
            nxt = os.path.join(cur, part)
            if is_last:
                add_unique(protected, nxt)
                if os.path.islink(nxt) and hops_left > 0:
                    link_target = os.readlink(nxt)
                    resolved_next = (
                        link_target if os.path.isabs(link_target) else os.path.normpath(os.path.join(cur, link_target))
                    )
                    walk(resolved_next, hops_left - 1)
                    return
                add_unique(protected, os.path.realpath(nxt))
                return
            if os.path.islink(nxt):
                add_unique(ancestors, nxt)
                remaining = parts[i + 1 :]
                add_unique(protected, os.path.join(nxt, *remaining))
                if hops_left > 0:
                    link_target = os.readlink(nxt)
                    resolved_dir = (
                        link_target if os.path.isabs(link_target) else os.path.normpath(os.path.join(cur, link_target))
                    )
                    walk(os.path.join(resolved_dir, *remaining), hops_left - 1)
                    return
            # Literal-deny missing ancestors too so a sandboxed process cannot symlink or mv a prepared dir into place.
            add_unique(ancestors, nxt)
            cur = nxt

    walk(raw, 40)


def _ancestor_stop_set() -> set[str]:
    real_tmp = Path(os.path.realpath(tempfile.gettempdir()))
    real_home = Path(os.path.realpath(Path.home()))
    stop = {
        "/",
        os.path.realpath("/"),
        os.path.abspath(str(Path.home())),
        str(real_home),
        str(real_tmp),
        "/tmp",
        "/private",
        "/private/tmp",
        "/var",
        "/private/var",
        "/Users",
    }
    stop.update(str(p) for p in real_tmp.parents)
    stop.update(str(p) for p in real_home.parents)
    return stop


def _pi_protected_rules() -> tuple[list[str], list[str]]:
    """Return (subpath_protected, literal_denied_ancestors) for all Pi/outside-agent config and bin paths."""
    protected: list[str] = []
    raw_ancestors: list[str] = []
    for p in _raw_pi_protected_targets():
        _walk_protected_target(p, protected, raw_ancestors)
    stop = _ancestor_stop_set()
    ancestors = [a for a in raw_ancestors if a not in stop]
    return protected, ancestors


def _pi_protected_paths() -> list[str]:
    """Pi/outside-agent config and bin paths that decide what later agents may do; never writable in sandbox."""
    protected, _ = _pi_protected_rules()
    return protected


