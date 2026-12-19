from __future__ import annotations

import datetime as _dt
import sys
from datetime import datetime
from typing import Any

# macOS system Python 3.9 compatibility (datetime.UTC was added in 3.11)
UTC = getattr(_dt, "UTC", _dt.timezone.utc)  # noqa: UP017


def _now() -> datetime:
    return datetime.now().astimezone()


def _say(msg: str, out: Any = None) -> None:
    print(f"[outside-agent] {msg}", file=out or sys.stderr)
