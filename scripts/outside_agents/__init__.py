"""Implementation of scripts/outside_agent.py, split by concern."""

import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent
for _p in (_SCRIPTS, _SCRIPTS / "credentials"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
