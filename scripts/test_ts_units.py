#!/usr/bin/env python3
"""Run the TypeScript unit tests with node --test and typecheck extensions/ against the Pi release on this host.

*.test.ts files need no packages; *.pi.test.ts files import Pi's and run against its installed node_modules."""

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
        files = sorted(str(p) for p in EXTENSIONS.rglob("*.test.ts") if not p.name.endswith(".pi.test.ts"))
        self.assertTrue(files, "no extensions/**/*.test.ts found")
        res = subprocess.run(["node", "--test", *files], text=True, capture_output=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout[-4000:] + res.stderr[-2000:])


class TestAgainstInstalledPi(unittest.TestCase):
    """Runs in a mirror dir whose node_modules is Pi's, so checks use the Pi that loads the extensions."""

    def _mirror(self, tmp: str) -> pathlib.Path:
        nm = _pi_node_modules()
        if not nm:
            if os.environ.get("H2_REQUIRE_PI") == "1" or os.environ.get("H2_STRICT_TESTS") == "1":
                self.fail("the Pi install's node_modules not found (H2_REQUIRE_PI=1)")
            self.skipTest("the Pi install's node_modules not found")
        root = pathlib.Path(tmp)
        (root / "extensions").symlink_to(EXTENSIONS)
        (root / "hooks").symlink_to(REPO_ROOT / "hooks")
        (root / "templates").symlink_to(REPO_ROOT / "templates")
        (root / "node_modules").symlink_to(nm)
        (root / "package.json").symlink_to(REPO_ROOT / "package.json")
        return root

    def test_extensions_typecheck_against_installed_pi(self) -> None:
        tsc = _tsc()
        if not tsc:
            if os.environ.get("H2_REQUIRE_TSC") == "1" or os.environ.get("H2_STRICT_TESTS") == "1":
                self.fail("tsc not found (H2_REQUIRE_TSC=1)")
            self.skipTest("tsc not found")
        with tempfile.TemporaryDirectory() as tmp:
            root = self._mirror(tmp)
            base = json.loads((REPO_ROOT / "tsconfig.json").read_text())
            base["compilerOptions"]["preserveSymlinks"] = True
            (root / "tsconfig.json").write_text(json.dumps(base))
            res = subprocess.run([tsc, "--noEmit", "-p", str(root)], text=True, capture_output=True, timeout=300)
        self.assertEqual(res.returncode, 0, res.stdout[-4000:] + res.stderr[-2000:])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_pi_units(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._mirror(tmp)
            files = sorted(str(root / p.relative_to(REPO_ROOT)) for p in EXTENSIONS.rglob("*.pi.test.ts"))
            self.assertTrue(files, "no extensions/**/*.pi.test.ts found")
            res = subprocess.run(
                ["node", "--preserve-symlinks", "--preserve-symlinks-main", "--test", *files], text=True, capture_output=True, timeout=120
            )
        self.assertEqual(res.returncode, 0, res.stdout[-4000:] + res.stderr[-2000:])

if __name__ == "__main__":
    unittest.main()
