"""Atomic I/O and cross-process locking utilities for h2-workflow host sync."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import pathlib
import time
from datetime import datetime, timezone
from typing import Iterator, Optional

import agentfs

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

    agentfs.atomic_write_text(target, content, None if target.exists() else default_mode)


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
