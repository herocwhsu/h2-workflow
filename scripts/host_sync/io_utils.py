"""Atomic I/O and cross-process locking utilities for h2-workflow host sync."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import pathlib
import tempfile
import time
from datetime import datetime, timezone
from typing import Iterator, Optional

STATE_FILENAME = "h2-workflow-sync-state.json"
LEGACY_STATE_FILENAMES = ("pi-workflow-sync-state.json",)
DEFAULT_LOCK_TIMEOUT_S = 15.0


class SyncLockTimeout(RuntimeError):
    """Raised when another sync-host process holds the lock past the timeout."""


class DanglingSymlinkError(OSError):
    """Raised when attempting an atomic write through a dangling symlink."""


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def read_text_or_empty(path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def atomic_write(path: pathlib.Path, content: str, default_mode: Optional[int] = None) -> None:
    if path.is_symlink():
        if not path.exists():
            raise DanglingSymlinkError(f"Refusing to write through dangling symlink: {path}")
        target = path.resolve()
    else:
        target = path

    target.parent.mkdir(parents=True, exist_ok=True)
    mode = None
    if target.exists():
        mode = target.stat().st_mode & 0o777
    elif default_mode is not None:
        mode = default_mode

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def sync_lock(agent_dir: pathlib.Path, timeout_s: float = DEFAULT_LOCK_TIMEOUT_S) -> Iterator[None]:
    """Acquire an exclusive interprocess lock using non-blocking retries."""
    agent_dir.mkdir(parents=True, exist_ok=True)
    lock_path = agent_dir / f"{STATE_FILENAME}.lock"
    deadline = time.monotonic() + max(0.0, timeout_s)
    with open(lock_path, "w", encoding="utf-8") as lock_fh:
        while True:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise SyncLockTimeout(f"Another host sync holds {lock_path}") from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
