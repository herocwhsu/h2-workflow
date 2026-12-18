#!/usr/bin/env python3
"""Credentials are read and written in one place: credstore.py, reached through agent-cred."""

import pathlib
import re
import subprocess
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
ALLOWED = {"scripts/credentials/credstore.py", "scripts/host_sync/catalog.py", "extensions/kiro-provider.ts", "scripts/sync-host.py",
           "scripts/kiro-gateway/kiro-gateway.sh",  # recognises legacy alias text to rewrite it
           "scripts/migrate-from-pi-workflow.sh"}  # one-time helper that mentions the old namespace
BACKEND_CALL = re.compile(r"secret-tool\s+(lookup|store|clear|search)|(find|add|delete)-generic-password|\"secret-tool\"|\"security\"")
OLD_NAMESPACE = re.compile(r"agent-skills-setup:")


def tracked_code():
    for rel in subprocess.check_output(["git", "ls-files"], cwd=REPO, text=True).splitlines():
        if rel.endswith((".sh", ".py", ".ts")) and not pathlib.Path(rel).name.startswith("test_") and rel not in ALLOWED:
            yield rel, (REPO / rel).read_text(encoding="utf-8", errors="replace")


class TestOneCredentialPath(unittest.TestCase):
    def offenders(self, pattern):
        out = []
        for rel, text in tracked_code():
            lines = text.splitlines()
            for n, line in enumerate(lines, 1):
                if not pattern.search(line):
                    continue
                # Claude Code's own keychain item is not ours to route.
                if any("Claude Code-credentials" in near for near in lines[max(0, n - 9):n + 8]):
                    continue
                out.append(f"{rel}:{n}")
        return out

    def test_only_credstore_talks_to_security_or_secret_tool(self):
        self.assertEqual(self.offenders(BACKEND_CALL), [], "route credential access through agent-cred / credstore.py")

    def test_the_old_namespace_is_named_only_inside_credstore(self):
        self.assertEqual(self.offenders(OLD_NAMESPACE), [], "the namespace lives in credstore.py (and catalog.py's legacy list)")


if __name__ == "__main__":
    unittest.main()
