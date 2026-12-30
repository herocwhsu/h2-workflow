"""Runtime state under ~/.pi/agent: legacy migration and the SDK venv used by polish-input."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import uuid
from typing import Optional

import agentfs

LEGACY_RUNTIME_DIRNAME = ".agent-skills-setup"
LEGACY_MIGRATED_MARKER = ".legacy-runtime-migrated"
LEGACY_RUNTIME_FILES = ("config.sh", "outside-agents.conf", "credentials.json", "kiro-gateway.state")
REQUIREMENTS_FILENAME = "requirements-runtime.txt"
VENV_STAMP = ".requirements.sha256"
_PIP_TIMEOUT_S = 300


def _copy_private(src: pathlib.Path, dst: pathlib.Path) -> None:
    """Copy src to dst, created 0600 from the start so secrets are never briefly world-readable."""
    with open(src, "rb") as inp:
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(inp, out)
        except BaseException:
            dst.unlink(missing_ok=True)
            raise


def _load_json_object(path: pathlib.Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return data


def _missing_credentials(src: pathlib.Path, dst: pathlib.Path) -> Optional[dict]:
    """Keys present only in the legacy store, or None when either file cannot be read as a JSON object."""
    try:
        old, cur = _load_json_object(src), _load_json_object(dst)
    except (OSError, ValueError):
        return None
    return {k: v for k, v in old.items() if k not in cur}


def _merge_credentials(src: pathlib.Path, dst: pathlib.Path, warnings: list[str]) -> bool:
    """Add keys that exist only in the legacy store, so credentials saved before the first sync survive."""
    missing = _missing_credentials(src, dst)
    if not missing:
        return False
    try:
        cur = _load_json_object(dst)
        cur.update(missing)
        agentfs.atomic_write_text(dst, json.dumps(cur, indent=2), mode=0o600)
        return True
    except (OSError, ValueError) as exc:
        warnings.append(f"legacy-runtime: cannot merge credentials.json: {exc}")
        return False


def _mark_migrated(marker: pathlib.Path) -> None:
    """Migration is one-way and done once, so a later `agent-cred delete` is not undone by a re-merge."""
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("migrated\n", encoding="utf-8")
    except OSError:
        pass


def reconcile_legacy_runtime(
    home_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    apply: bool,
    warnings: list[str],
) -> str:
    """Copy runtime files from the retired ~/.agent-skills-setup when missing. Never overwrites or deletes."""
    legacy = home_dir / LEGACY_RUNTIME_DIRNAME
    marker = pi_agent_dir / LEGACY_MIGRATED_MARKER
    if not legacy.is_dir() or marker.exists():
        return "unchanged"

    def exists(p: pathlib.Path) -> bool:
        return p.exists() or p.is_symlink()

    pending = [n for n in LEGACY_RUNTIME_FILES if (legacy / n).is_file() and not exists(pi_agent_dir / n)]
    merge_creds = False
    comparable = True
    cur_creds = pi_agent_dir / "credentials.json"
    if (legacy / "credentials.json").is_file() and cur_creds.is_file() and not cur_creds.is_symlink():
        missing = _missing_credentials(legacy / "credentials.json", cur_creds)
        if missing is None:
            comparable = False
            if apply:
                warnings.append("legacy-runtime: cannot compare credentials.json files; will retry")
        else:
            merge_creds = bool(missing)
    if not pending and not merge_creds:
        if apply and comparable:
            _mark_migrated(marker)
        return "unchanged"
    if not apply:
        return "changed"

    pi_agent_dir.mkdir(parents=True, exist_ok=True)
    done = 0
    warned = len(warnings)
    for name in pending:
        try:
            _copy_private(legacy / name, pi_agent_dir / name)
            done += 1
        except OSError as exc:
            warnings.append(f"legacy-runtime: could not copy {name}: {exc}")
    if merge_creds and _merge_credentials(legacy / "credentials.json", pi_agent_dir / "credentials.json", warnings):
        done += 1
    if len(warnings) == warned:
        _mark_migrated(marker)
    return "changed" if done else "unchanged"


def _stamp_matches(stamp: pathlib.Path, digest: str) -> bool:
    try:
        return stamp.read_text(encoding="utf-8").strip() == digest
    except (OSError, UnicodeDecodeError):
        return False


def runtime_venv_is_ready(repo_dir: pathlib.Path, pi_agent_dir: pathlib.Path) -> bool:
    """Return True when the runtime venv is up to date or intentionally not required."""
    req = repo_dir / REQUIREMENTS_FILENAME
    if not req.is_file() or os.environ.get("H2_WORKFLOW_SKIP_RUNTIME_VENV") == "1":
        return True
    venv = pi_agent_dir / "venv"
    if venv.is_symlink():
        return False
    digest = hashlib.sha256(req.read_bytes()).hexdigest()
    return (venv / "bin" / "python").exists() and _stamp_matches(venv / VENV_STAMP, digest)


def reconcile_runtime_venv(
    repo_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    apply: bool,
    allow_network: bool,
    warnings: list[str],
) -> str:
    """Ensure ~/.pi/agent/venv holds the SDKs pinned in requirements-runtime.txt.

    The new venv is built beside the old one and swapped in only after pip succeeds, so a failed
    or interrupted build never replaces a working venv with an empty one.
    """
    req = repo_dir / REQUIREMENTS_FILENAME
    if not req.is_file():
        return "skipped"
    digest = hashlib.sha256(req.read_bytes()).hexdigest()
    venv = pi_agent_dir / "venv"
    if venv.is_symlink():
        warnings.append(f"runtime-venv: {venv} is a symlink; skipping")
        return "skipped"
    if (venv / "bin" / "python").exists() and _stamp_matches(venv / VENV_STAMP, digest):
        return "unchanged"
    if os.environ.get("H2_WORKFLOW_SKIP_RUNTIME_VENV") == "1":
        return "skipped"
    if not allow_network:
        return "needs-network"
    if not apply:
        return "changed"

    pi_agent_dir.mkdir(parents=True, exist_ok=True)
    staging = pathlib.Path(tempfile.mkdtemp(prefix="venv.new-", dir=pi_agent_dir))
    try:
        for cmd in (
            [sys.executable, "-m", "venv", "--clear", str(staging)],
            [str(staging / "bin" / "python"), "-m", "pip", "install", "--quiet", "-r", str(req)],
        ):
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_PIP_TIMEOUT_S)
            except (OSError, subprocess.TimeoutExpired) as exc:
                warnings.append(f"runtime-venv: {exc}")
                return "skipped"
            if proc.returncode != 0:
                tail = (proc.stderr or proc.stdout).strip()[-300:]
                warnings.append(f"runtime-venv: `{' '.join(cmd[:3])}` failed: {tail}")
                return "skipped"
        (staging / VENV_STAMP).write_text(digest + "\n", encoding="utf-8")
        old = None
        if venv.exists():
            old = pi_agent_dir / f"venv.old-{uuid.uuid4().hex}"
            os.replace(venv, old)
        try:
            os.replace(staging, venv)
        except OSError:
            if old is not None:
                os.replace(old, venv)
            raise
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)
        return "changed"
    except OSError as exc:
        warnings.append(f"runtime-venv: {exc}")
        return "skipped"
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _reconcile_bin_link(
    src: pathlib.Path,
    dst: pathlib.Path,
    label: str,
    apply: bool,
    warnings: list[str],
) -> str:
    if not src.is_file():
        return "skipped"
    if dst.is_symlink():
        try:
            if dst.resolve() == src:
                return "unchanged"
        except OSError:
            pass
    elif dst.exists():
        warnings.append(f"{label}: {dst} exists as a regular file; skipping")
        return "skipped"
    if apply:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink():
            dst.unlink()
        dst.symlink_to(src)
    return "changed"


def reconcile_agent_cred_link(
    repo_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    apply: bool,
    warnings: list[str],
) -> str:
    """Ensure ~/.pi/agent/bin/agent-cred points at this checkout, so configs can call a stable path."""
    return _reconcile_bin_link(
        (repo_dir / "scripts" / "credentials" / "agent-cred").resolve(),
        pi_agent_dir / "bin" / "agent-cred",
        "agent-cred",
        apply,
        warnings,
    )


def reconcile_outside_agent_link(
    repo_dir: pathlib.Path,
    pi_agent_dir: pathlib.Path,
    apply: bool,
    warnings: list[str],
) -> str:
    """Ensure ~/.pi/agent/bin/outside-agent points at this checkout's scripts/outside-agent.sh."""
    return _reconcile_bin_link(
        (repo_dir / "scripts" / "outside-agent.sh").resolve(),
        pi_agent_dir / "bin" / "outside-agent",
        "outside-agent",
        apply,
        warnings,
    )
