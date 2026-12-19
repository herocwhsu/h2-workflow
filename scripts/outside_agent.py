#!/usr/bin/env python3
"""Pick a working outside CLI agent per call. See docs/superpowers/specs/2026-10-05-outside-agent-design.md.

Thin CLI entry point; the implementation lives in scripts/outside_agents/.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from outside_agents.commands import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
