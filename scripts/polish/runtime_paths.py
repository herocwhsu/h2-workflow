"""Where polish finds its runtime: the Pi agent dir, the legacy per-repo dir, and their venvs."""

from __future__ import annotations

import site
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentfs  # noqa: E402


def repo_id(start: str) -> str:
    """Repo id from the nearest .skills-repo-id at or above `start`.

    Mirrors _skills_repo_id in lib/lib.sh. Two repos installed on one machine
    must not share runtime state; absent a marker, keep the historical name.
    """
    d = Path(start).resolve()
    for cand in (d, *d.parents):
        marker = cand / ".skills-repo-id"
        if marker.is_file():
            return marker.read_text().split("\n")[0].strip() or "agent-skills-setup"
    return "agent-skills-setup"


LEGACY_RUNTIME_ID = repo_id(__file__)


def runtime_dirs() -> list[Path]:
    primary = agentfs.agent_dir()
    legacy = Path.home() / f".{LEGACY_RUNTIME_ID}"
    return [primary] if primary == legacy else [primary, legacy]


def add_runtime_site_packages() -> None:
    """Add isolated runtime venv site-packages to sys.path so installed SDKs are importable."""
    for rt_dir in runtime_dirs():
        for venv_name in ("venv", ".venv"):
            vdir = rt_dir / venv_name
            if vdir.is_dir():
                sps = list(vdir.glob("lib/python*/site-packages")) + list(vdir.glob("Lib/site-packages"))
                for sp in sps:
                    if sp.is_dir():
                        site.addsitedir(str(sp))
