"""Pi package check and installation for h2-workflow host sync."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess


def normalize_pkg_id(spec: str) -> str:
    s = spec.strip()
    if s.startswith("npm:"):
        rest = s[4:]
        if rest.startswith("@"):
            parts = rest.split("/", 1)
            if len(parts) == 2 and "@" in parts[1]:
                rest = f"{parts[0]}/{parts[1].split('@', 1)[0]}"
        elif "@" in rest:
            rest = rest.split("@", 1)[0]
        return f"npm:{rest}"
    if s.startswith("git:") or s.startswith("https://") or s.startswith("http://"):
        return s.split("@", 1)[0].rstrip("/")
    return s


def installed_workflow_roots(agent_dir: pathlib.Path, home: pathlib.Path | None = None) -> list[pathlib.Path]:
    try:
        settings = json.loads((agent_dir / 'settings.json').read_text(encoding='utf-8'))
        packages = settings.get('packages', [])
        if not isinstance(packages, list):
            return []
    except (OSError, ValueError, AttributeError):
        return []
    roots = []
    for item in packages:
        spec = item if isinstance(item, str) else item.get('source') if isinstance(item, dict) else None
        if not isinstance(spec, str):
            continue
        if re.fullmatch(r'(?:git:)?(?:(?:https?://|ssh://)(?:[^/@]+@)?github\.com/|(?:[^/@]+@)?github\.com[:/])herocwhsu/h2-workflow(?:\.git)?(?:@.+)?', spec):
            root = agent_dir / 'git/github.com/herocwhsu/h2-workflow'
            if root.is_dir():
                roots.append(root.resolve())
        elif not spec.startswith(('git:', 'npm:', 'http:', 'https:', 'ssh:', 'git@')):
            root = (home / spec[2:] if home is not None and spec.startswith('~/') else pathlib.Path(spec).expanduser())
            if not root.is_absolute():
                root = agent_dir / root
            try:
                if json.loads((root / 'package.json').read_text(encoding='utf-8')).get('name') == 'h2-workflow':
                    roots.append(root.resolve())
            except (OSError, ValueError, AttributeError):
                pass
    return roots


def reconcile_packages(
    pi_agent_dir: pathlib.Path,
    desired_packages: list[str],
    apply: bool,
    install_packages: bool,
    warnings: list[str],
) -> tuple[list[str], list[str], bool]:
    """Check declared Pi packages; optionally install missing ones via `pi install`.

    Passes H2_WORKFLOW_DISABLE_AUTO_SYNC=1 to child `pi install` processes so a
    nested Pi invocation cannot re-enter the host-sync lock.
    """
    if not desired_packages:
        return ([], [], False)

    settings_path = pi_agent_dir / "settings.json"
    installed_ids: set[str] = set()
    if settings_path.is_file():
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            for item in settings.get("packages", []) or []:
                if isinstance(item, str):
                    installed_ids.add(normalize_pkg_id(item))
                elif isinstance(item, dict) and isinstance(item.get("source"), str):
                    installed_ids.add(normalize_pkg_id(item["source"]))
        except (json.JSONDecodeError, OSError) as exc:
            warnings.append(f"packages: could not read {settings_path} ({exc})")

    missing = [pkg for pkg in desired_packages if normalize_pkg_id(pkg) not in installed_ids]
    if not missing:
        return ([], [], False)

    if not apply:
        return ([f"package:{p}" for p in missing], missing, True)

    if not install_packages:
        return ([], missing, False)

    pi_bin = shutil.which("pi")
    if not pi_bin:
        warnings.append(f"packages: 'pi' not on PATH; install manually: pi install {' '.join(missing)}")
        return ([], missing, False)

    child_env = dict(os.environ)
    child_env["H2_WORKFLOW_DISABLE_AUTO_SYNC"] = "1"
    installed_now: list[str] = []
    still_missing: list[str] = []
    for pkg in missing:
        try:
            proc = subprocess.run(
                [pi_bin, "install", pkg],
                env=child_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode == 0:
                installed_now.append(f"package:{pkg}")
            else:
                still_missing.append(pkg)
                err = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["unknown error"]
                warnings.append(f"packages: `pi install {pkg}` failed: {err[0]}")
        except (OSError, subprocess.SubprocessError) as exc:
            still_missing.append(pkg)
            warnings.append(f"packages: `pi install {pkg}` failed: {exc}")
    return (installed_now, still_missing, bool(installed_now))
