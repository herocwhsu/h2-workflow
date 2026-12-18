"""Per-host skill profile management (common, work, private) for h2-workflow."""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
from typing import Any, Optional

from .io_utils import DanglingSymlinkError, atomic_write

HOST_LOCAL_FILENAME = "host-local.json"
EXTERNAL_SKILLS_DIRNAME = "external-skills"
_SAFE_EXT_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_SAFE_GITHUB_REPO_RE = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_SAFE_GIT_SHA_RE = re.compile(r"\A[0-9a-fA-F]{40}\Z")


def read_host_profiles(pi_agent_dir: pathlib.Path) -> list[str]:
    """Read host-local enabled profiles from ~/.pi/agent/host-local.json."""
    path = pi_agent_dir / HOST_LOCAL_FILENAME
    if not path.is_file():
        return []
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    raw = parsed.get("profiles") if isinstance(parsed, dict) else None
    if not isinstance(raw, list):
        return []
    seen: list[str] = []
    for item in raw:
        if isinstance(item, str):
            name = item.strip().lower()
            if name and name != "common" and name not in seen:
                seen.append(name)
    return seen


def write_host_profiles(
    pi_agent_dir: pathlib.Path,
    profiles: list[str],
    valid_profiles: set[str],
    apply: bool,
    warnings: list[str],
) -> tuple[str, list[str]]:
    """Persist host-local profiles (excluding implicit 'common').

    Refuses to overwrite existing profiles if any requested name is unknown so a
    typo like `wrok` never silently wipes the host's configured profile set.
    """
    existing = read_host_profiles(pi_agent_dir)
    normalized: list[str] = []
    unknown: list[str] = []
    for raw in profiles:
        name = raw.strip().lower()
        if not name or name in ("common", "none", "off"):
            continue
        if valid_profiles and name not in valid_profiles:
            unknown.append(name)
            continue
        if name not in normalized:
            normalized.append(name)

    if unknown:
        warnings.append(
            f"profile: unknown profile(s) {', '.join(repr(u) for u in unknown)} "
            f"(available: {', '.join(sorted(valid_profiles))}); existing profiles unchanged"
        )
        return ("skipped", existing)

    path = pi_agent_dir / HOST_LOCAL_FILENAME
    if existing == normalized:
        return ("unchanged", normalized)

    if apply:
        payload: dict[str, Any] = {}
        if path.is_file():
            try:
                cur = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(cur, dict):
                    payload = cur
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                payload = {}
        payload["profiles"] = normalized
        try:
            atomic_write(path, json.dumps(payload, indent=2) + "\n", default_mode=0o644)
        except DanglingSymlinkError as exc:
            warnings.append(f"profile: {exc}")
            return ("skipped", existing)
    return ("changed", normalized)


def _safe_external_subpath(ext_root: pathlib.Path, subpath: str) -> Optional[pathlib.Path]:
    root_res = ext_root.resolve()
    cand = (root_res / (subpath or ".")).resolve()
    try:
        cand.relative_to(root_res)
    except ValueError:
        return None
    return cand


def resolve_active_skill_paths(
    repo_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    host_cfg: dict[str, Any],
    active_profiles: list[str],
) -> list[str]:
    """Return absolute skill directories for active non-common profiles."""
    profiles_cfg = host_cfg.get("profiles") if isinstance(host_cfg.get("profiles"), dict) else {}
    paths: list[str] = []
    for prof in active_profiles:
        cfg = profiles_cfg.get(prof)
        if not isinstance(cfg, dict):
            continue
        skill_dir = cfg.get("skillDir")
        if isinstance(skill_dir, str) and skill_dir:
            candidate = (repo_dir / skill_dir).resolve()
            if candidate.is_dir():
                paths.append(str(candidate))
        for ext in cfg.get("externalSkills") or []:
            if not isinstance(ext, dict):
                continue
            name = ext.get("name")
            if not isinstance(name, str) or not name or not _SAFE_EXT_NAME_RE.match(name):
                continue
            ext_root = pi_agent_dir / EXTERNAL_SKILLS_DIRNAME / name
            subpath = ext.get("subpath") if isinstance(ext.get("subpath"), str) else "."
            ext_skills = _safe_external_subpath(ext_root, subpath)
            if ext_skills is not None and ext_skills.is_dir():
                paths.append(str(ext_skills))
    return paths


def reconcile_runtime_lib(
    repo_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    apply: bool,
    warnings: list[str],
) -> str:
    """Ensure ~/.pi/agent/lib.sh points to <h2-workflow>/lib/lib.sh."""
    src = (repo_dir / "lib" / "lib.sh").resolve()
    if not src.is_file():
        return "skipped"
    dst = pi_agent_dir / "lib.sh"
    if dst.is_symlink():
        try:
            if dst.resolve() == src:
                return "unchanged"
        except OSError:
            pass
    elif dst.exists():
        warnings.append(f"runtime-lib: {dst} exists as regular file; skipping symlink")
        return "skipped"

    if apply:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink():
            dst.unlink()
        dst.symlink_to(src)
    return "changed"


def reconcile_external_profile_skills(
    pi_agent_dir: pathlib.Path,
    host_cfg: dict[str, Any],
    active_profiles: list[str],
    apply: bool,
    allow_network: bool,
    warnings: list[str],
) -> tuple[list[str], list[str]]:
    """Ensure external GitHub skills declared by active profiles are checked out at pinned ref.

    Returns (changed_labels, missing_labels).
    """
    profiles_cfg = host_cfg.get("profiles") if isinstance(host_cfg.get("profiles"), dict) else {}
    changed: list[str] = []
    missing: list[str] = []

    for prof in active_profiles:
        cfg = profiles_cfg.get(prof)
        if not isinstance(cfg, dict):
            continue
        for ext in cfg.get("externalSkills") or []:
            if not isinstance(ext, dict):
                continue
            name = ext.get("name")
            repo = ext.get("repo")
            ref = ext.get("ref")
            if not (isinstance(name, str) and isinstance(repo, str) and isinstance(ref, str)):
                continue
            if not _SAFE_EXT_NAME_RE.match(name):
                warnings.append(f"external-skill: invalid name {name!r}; skipping")
                continue
            if not _SAFE_GITHUB_REPO_RE.match(repo) or not _SAFE_GIT_SHA_RE.match(ref):
                warnings.append(f"external-skill ({name}): invalid repo or pinned commit SHA; skipping")
                continue
            dest = pi_agent_dir / EXTERNAL_SKILLS_DIRNAME / name
            current_sha: Optional[str] = None
            if (dest / ".git").exists():
                try:
                    proc = subprocess.run(
                        ["git", "-C", str(dest), "rev-parse", "HEAD"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if proc.returncode == 0:
                        current_sha = proc.stdout.strip()
                except (OSError, subprocess.SubprocessError) as exc:
                    warnings.append(f"external-skill ({name}): git rev-parse failed: {exc}")
                    continue
            if current_sha == ref:
                continue

            label = f"external-skill:{name}"
            if not apply:
                changed.append(label)
                continue
            if not allow_network:
                missing.append(name)
                continue

            dest.parent.mkdir(parents=True, exist_ok=True)
            url = f"https://github.com/{repo}.git"
            try:
                if not (dest / ".git").exists():
                    subprocess.run(["git", "init", "-q", str(dest)], check=True, timeout=15)
                    subprocess.run(["git", "-C", str(dest), "remote", "add", "origin", url], check=True, timeout=10)
                else:
                    set_url = subprocess.run(
                        ["git", "-C", str(dest), "remote", "set-url", "origin", url],
                        capture_output=True,
                        timeout=10,
                    )
                    if set_url.returncode != 0:
                        subprocess.run(["git", "-C", str(dest), "remote", "add", "origin", url], check=True, timeout=10)
                subprocess.run(
                    ["git", "-C", str(dest), "fetch", "-q", "--depth", "1", "--", "origin", ref],
                    check=True,
                    timeout=60,
                )
                subprocess.run(
                    ["git", "-C", str(dest), "checkout", "-q", "--force", "FETCH_HEAD"],
                    check=True,
                    timeout=15,
                )
                changed.append(label)
            except (OSError, subprocess.SubprocessError) as exc:
                missing.append(name)
                warnings.append(f"external-skill ({name}): failed to fetch {repo}@{ref[:8]}: {exc}")

    return (changed, missing)


def discover_active_cli_skills(
    repo_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    host_cfg: dict[str, Any],
    active_profiles: list[str],
    warnings: list[str],
) -> dict[str, pathlib.Path]:
    """Return {skill_name: resolved_skill_dir} for common + active profiles."""
    profiles_cfg = host_cfg.get("profiles") if isinstance(host_cfg.get("profiles"), dict) else {}
    ordered_profiles: list[str] = ["common"]
    for prof in active_profiles:
        if prof not in ordered_profiles:
            ordered_profiles.append(prof)

    skills: dict[str, pathlib.Path] = {}

    def _register(name: str, src: pathlib.Path) -> None:
        if not _SAFE_EXT_NAME_RE.match(name):
            return
        res = src.resolve()
        if name in skills and skills[name] != res:
            warnings.append(f"cli-skills: duplicate skill {name!r}; keeping {skills[name]}")
            return
        skills[name] = res

    for prof in ordered_profiles:
        cfg = profiles_cfg.get(prof)
        if not isinstance(cfg, dict):
            continue
        skill_dir = cfg.get("skillDir")
        if isinstance(skill_dir, str) and skill_dir:
            base = (repo_dir / skill_dir).resolve()
            if base.is_dir():
                for child in sorted(base.iterdir(), key=lambda p: p.name):
                    if child.is_dir() and (child / "SKILL.md").is_file():
                        _register(child.name, child)
        for ext in cfg.get("externalSkills") or []:
            if not isinstance(ext, dict):
                continue
            name = ext.get("name")
            if not isinstance(name, str) or not name or not _SAFE_EXT_NAME_RE.match(name):
                continue
            ext_root = pi_agent_dir / EXTERNAL_SKILLS_DIRNAME / name
            subpath = ext.get("subpath") if isinstance(ext.get("subpath"), str) else "."
            ext_skills = _safe_external_subpath(ext_root, subpath)
            if ext_skills is None or not ext_skills.is_dir():
                continue
            if (ext_skills / "SKILL.md").is_file():
                _register(name, ext_skills)
            else:
                for child in sorted(ext_skills.iterdir(), key=lambda p: p.name):
                    if child.is_dir() and (child / "SKILL.md").is_file():
                        _register(child.name, child)

    return skills


def points_into_renamed_clone(target: str, subdir: str) -> bool:
    """True when a link target lies in `<...>/pi-workflow/<subdir>`, the repo's name before it became h2-workflow."""
    parts = pathlib.PurePath(target).parts
    return any(a == "pi-workflow" and b == subdir for a, b in zip(parts, parts[1:]))


def _is_managed_skill_link(entry: pathlib.Path, managed_roots: tuple[pathlib.Path, ...]) -> bool:
    if not entry.is_symlink():
        return False
    candidates: list[str] = []
    try:
        raw = os.readlink(entry)
        candidates.append(os.path.normpath(os.path.join(str(entry.parent), raw)))
    except OSError:
        pass
    try:
        candidates.append(str(entry.resolve()))
    except OSError:
        pass
    for root in managed_roots:
        prefix = str(root) + os.sep
        for cand in candidates:
            if cand.startswith(prefix):
                return True
    return any(points_into_renamed_clone(c, "skills") for c in candidates)


def reconcile_cli_profile_skills(
    repo_dir: pathlib.Path,
    home_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    host_cfg: dict[str, Any],
    active_profiles: list[str],
    apply: bool,
    warnings: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """Symlink active profile skills into installed standalone CLI skills directories.

    Only creates or prunes symlinks targeting <repo_dir>/skills or <pi_agent_dir>/external-skills,
    never touching built-in dirs (e.g. ~/.codex/skills/.system) or user-owned directories.
    Returns (changed, unchanged, skipped).
    """
    desired = discover_active_cli_skills(repo_dir, pi_agent_dir, host_cfg, active_profiles, warnings)
    managed_roots = (
        (repo_dir / "skills").resolve(),
        (pi_agent_dir / EXTERNAL_SKILLS_DIRNAME).resolve(),
    )
    targets = (
        ("claude", home_dir / ".claude" / "skills", (home_dir / ".claude",)),
        ("codex", home_dir / ".codex" / "skills", (home_dir / ".codex",)),
        (
            "agy",
            home_dir / ".gemini" / "antigravity-cli" / "skills",
            (home_dir / ".gemini" / "antigravity-cli", home_dir / ".gemini" / "config"),
        ),
    )

    changed: list[str] = []
    unchanged: list[str] = []
    skipped: list[str] = []

    for agent, skills_dir, install_markers in targets:
        if not any(m.is_dir() for m in install_markers):
            skipped.append(f"{agent}-skills (not installed)")
            continue
        if skills_dir.is_symlink():
            warnings.append(f"{agent}-skills: {skills_dir} is a symlink; skipping")
            skipped.append(f"{agent}-skills")
            continue

        agent_changed = False
        if desired and apply:
            skills_dir.mkdir(parents=True, exist_ok=True)

        for name, src in desired.items():
            dst = skills_dir / name
            if dst.is_symlink():
                try:
                    if dst.exists() and dst.resolve() == src:
                        continue
                except OSError:
                    pass
                if not _is_managed_skill_link(dst, managed_roots):
                    warnings.append(f"{agent}-skills: {dst} is a user-managed symlink; skipping")
                    continue
                if apply:
                    dst.unlink()
                    dst.symlink_to(src)
                agent_changed = True
            elif dst.exists():
                warnings.append(f"{agent}-skills: {dst} exists as non-symlink; skipping")
                continue
            else:
                if apply:
                    dst.symlink_to(src)
                agent_changed = True

        if skills_dir.is_dir():
            for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
                if entry.name in desired:
                    continue
                if _is_managed_skill_link(entry, managed_roots):
                    if apply:
                        entry.unlink()
                    agent_changed = True

        if agent_changed:
            changed.append(f"{agent}-skills")
        else:
            unchanged.append(f"{agent}-skills")

    return (changed, unchanged, skipped)
