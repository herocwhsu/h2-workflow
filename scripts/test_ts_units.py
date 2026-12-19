#!/usr/bin/env python3
"""Run the dependency-free TypeScript unit tests (extensions/**/*.test.ts) with node --test,
and typecheck extensions/ against the Pi release installed on this host."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
EXTENSIONS = REPO_ROOT / "extensions"


def _pi_node_modules() -> pathlib.Path | None:
    override = os.environ.get("PI_NODE_MODULES")
    if override:
        return pathlib.Path(override)
    install = pathlib.Path(os.environ.get("PI_CODING_AGENT_DIR") or pathlib.Path.home() / ".pi" / "agent") / "install"
    try:
        version = (install / "current-version").read_text().strip()
    except OSError:
        return None
    nm = install / "releases" / version / "node_modules"
    return nm if (nm / "@earendil-works" / "pi-coding-agent").is_dir() else None


def _tsc() -> str | None:
    local = REPO_ROOT / "node_modules" / ".bin" / "tsc"
    return str(local) if local.exists() else shutil.which("tsc")


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestTsUnits(unittest.TestCase):
    def test_extension_units(self) -> None:
        files = sorted(str(p) for p in EXTENSIONS.rglob("*.test.ts"))
        self.assertTrue(files, "no extensions/**/*.test.ts found")
        res = subprocess.run(["node", "--test", *files], text=True, capture_output=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout[-4000:] + res.stderr[-2000:])


class TestTypecheck(unittest.TestCase):
    def test_extensions_typecheck_against_installed_pi(self) -> None:
        tsc, nm = _tsc(), _pi_node_modules()
        if not tsc or not nm:
            self.skipTest("tsc or the Pi install's node_modules not found")
        # A mirror dir whose node_modules is Pi's: the check uses the Pi that loads the extensions, not a repo node_modules.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "extensions").symlink_to(EXTENSIONS)
            (root / "node_modules").symlink_to(nm)
            (root / "package.json").symlink_to(REPO_ROOT / "package.json")
            base = json.loads((REPO_ROOT / "tsconfig.json").read_text())
            base["compilerOptions"]["preserveSymlinks"] = True
            (root / "tsconfig.json").write_text(json.dumps(base))
            res = subprocess.run([tsc, "--noEmit", "-p", str(root)], text=True, capture_output=True, timeout=300)
        self.assertEqual(res.returncode, 0, res.stdout[-4000:] + res.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
