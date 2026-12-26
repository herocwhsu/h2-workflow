"""Pi agent dir lookup and atomic file writes shared by the scripts."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Optional


def agent_dir(home: Optional[Path] = None) -> Path:
    """`$PI_CODING_AGENT_DIR`, else `<home>/.pi/agent`; an empty variable counts as unset."""
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or (home or Path.home()) / ".pi" / "agent").expanduser()


def atomic_write_text(path: Path, content: str, mode: Optional[int] = None) -> None:
    """Write via a synced temp file and rename, so readers never see a partial file.

    The file keeps its current mode unless `mode` is given; a new file gets `mode` or 0o600.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None and path.exists():
        mode = path.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
