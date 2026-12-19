#!/usr/bin/env python3
"""TDD tests for h2-workflow global hooks (global-hook.sh, sh-check.sh, secret-scan.sh)."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
GLOBAL_HOOK = REPO_ROOT / "hooks" / "global-hook.sh"
SECRET_SCAN = REPO_ROOT / "hooks" / "secret-scan.sh"


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def _init_repo_ahead_of_origin(tmp: pathlib.Path) -> pathlib.Path:
    origin = tmp / "origin.git"
    work = tmp / "repo"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    env = _git_env()
    (work / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], check=True, env=env)
    subprocess.run(["git", "-C", str(work), "push", "-q", "-u", "origin", "HEAD"], check=True)

    # Local commit ahead of origin/main; working tree remains clean.
    (work / "app.py").write_text("print('v2')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "ahead"], check=True, env=env)
    return work


class TestGlobalHooks(unittest.TestCase):
    def test_edit_non_sh_fast_skips_for_claude_and_agy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            py_file = pathlib.Path(td) / "demo.py"
            py_file.write_text("x = 1\n", encoding="utf-8")

            claude_in = json.dumps({"tool_input": {"file_path": str(py_file)}, "cwd": td})
            r1 = subprocess.run(["bash", str(GLOBAL_HOOK), "claude", "edit"], input=claude_in, text=True, capture_output=True)
            self.assertEqual(r1.returncode, 0)
            self.assertEqual(r1.stdout.strip(), "")

            agy_in = json.dumps({"toolCall": {"args": {"TargetFile": str(py_file)}}, "workspacePaths": [td]})
            r2 = subprocess.run(["bash", str(GLOBAL_HOOK), "agy", "edit"], input=agy_in, text=True, capture_output=True)
            self.assertEqual(r2.returncode, 0)
            self.assertEqual(r2.stdout.strip(), "{}")

    def test_edit_broken_sh_still_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sh_file = pathlib.Path(td) / "broken.sh"
            sh_file.write_text("#!/usr/bin/env bash\nif true; then\n", encoding="utf-8")
            payload = json.dumps({"tool_input": {"file_path": str(sh_file)}, "cwd": td})
            res = subprocess.run(["bash", str(GLOBAL_HOOK), "claude", "edit"], input=payload, text=True, capture_output=True)
            self.assertEqual(res.returncode, 2)
            self.assertIn("syntax error", res.stderr.lower())

    def test_agy_edit_broken_sh_still_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sh_file = pathlib.Path(td) / "broken.sh"
            sh_file.write_text("#!/usr/bin/env bash\nif true; then\n", encoding="utf-8")
            payload = json.dumps({"toolCall": {"args": {"TargetFile": str(sh_file)}}, "workspacePaths": [td]})
            res = subprocess.run(["bash", str(GLOBAL_HOOK), "agy", "edit"], input=payload, text=True, capture_output=True)
            self.assertEqual(res.returncode, 2, res.stdout)
            self.assertIn("syntax error", res.stderr.lower())

    def test_codex_apply_patch_on_broken_sh_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(["git", "init", "-q", td], check=True)
            (pathlib.Path(td) / "broken.sh").write_text("#!/usr/bin/env bash\nif true; then\n", encoding="utf-8")
            patch = "*** Begin Patch\n*** Update File: broken.sh\n@@\n-x\n+y\n*** End Patch\n"
            payload = json.dumps({"cwd": td, "tool_input": {"input": patch}})
            res = subprocess.run(["bash", str(GLOBAL_HOOK), "codex", "edit"], input=payload, text=True, capture_output=True)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("syntax error", res.stderr.lower())

    def test_edit_fast_path_ignores_sh_lookalikes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stub = pathlib.Path(td) / "bin"
            stub.mkdir()
            marker = pathlib.Path(td) / "ran"
            (stub / "python3").write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
            (stub / "python3").chmod(0o755)
            env = {**os.environ, "PATH": f"{stub}:{os.environ['PATH']}"}
            payload = json.dumps({"cwd": td, "tool_input": {"file_path": f"{td}/a.js", "new_string": "arr.shift(); x.shape"}})
            res = subprocess.run(["bash", str(GLOBAL_HOOK), "claude", "edit"], input=payload, text=True, capture_output=True, env=env)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(marker.exists(), "fast path should skip edits that only mention .shift/.shape")

    def test_stop_ahead_of_upstream_clean_worktree_skips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _init_repo_ahead_of_origin(pathlib.Path(td))
            res = subprocess.run(["bash", str(SECRET_SCAN)], cwd=work, text=True, capture_output=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("SKIP", res.stdout)
            self.assertNotIn("Gitleaks secret scan", res.stdout)

    def test_stop_dirty_file_skips_osv_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _init_repo_ahead_of_origin(pathlib.Path(td))
            (work / "package-lock.json").write_text('{"name":"x","lockfileVersion":3}\n', encoding="utf-8")
            res = subprocess.run(["bash", str(SECRET_SCAN)], cwd=work, text=True, capture_output=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("Gitleaks secret scan", res.stdout)
            self.assertNotIn("OSV dependency scan", res.stdout)

    @unittest.skipUnless(shutil.which("gitleaks"), "gitleaks not installed")
    def test_stop_dirty_file_with_secret_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _init_repo_ahead_of_origin(pathlib.Path(td))
            # Construct a gitleaks-detectable fake GitHub PAT at runtime so this test file stays clean.
            fake_pat = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
            (work / "leak.txt").write_text(f"TOKEN={fake_pat}\n", encoding="utf-8")
            res = subprocess.run(["bash", str(SECRET_SCAN)], cwd=work, text=True, capture_output=True)
            self.assertEqual(res.returncode, 2)
            self.assertIn("gitleaks found potential secrets", res.stderr.lower())


SHELL_TRUE = "import subprocess\nsubprocess.run('ls', shell=True)\n"


def _semgrep_repo(tmp: pathlib.Path) -> pathlib.Path:
    work = _init_repo_ahead_of_origin(tmp)
    subprocess.run(["git", "-C", str(work), "push", "-q"], check=True)
    (work / "agent-harness.json").write_text(
        json.dumps({"stack": ["python"], "semgrep": {}}), encoding="utf-8"
    )
    (work / "bad.py").write_text(SHELL_TRUE, encoding="utf-8")
    return work


@unittest.skipUnless(shutil.which("semgrep"), "semgrep not installed")
class TestGlobalStopSemgrep(unittest.TestCase):
    def _stop(self, agent: str, work: pathlib.Path) -> subprocess.CompletedProcess:
        payload = json.dumps({"cwd": str(work), "workspacePaths": [str(work)]})
        return subprocess.run(
            ["bash", str(GLOBAL_HOOK), agent, "stop"], input=payload, text=True, capture_output=True,
            env={k: v for k, v in os.environ.items() if k != "OUTSIDE_AGENT_PURPOSE"},
        )

    def test_claude_stop_blocks_on_semgrep_finding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _semgrep_repo(pathlib.Path(td))
            res = self._stop("claude", work)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("h2-python-subprocess-shell-true", res.stderr)

    def test_codex_stop_blocks_on_semgrep_finding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _semgrep_repo(pathlib.Path(td))
            res = self._stop("codex", work)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("h2-python-subprocess-shell-true", res.stderr)

    def test_agy_stop_emits_one_json_reply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _semgrep_repo(pathlib.Path(td))
            res = self._stop("agy", work)
            self.assertEqual(res.returncode, 0, res.stderr)
            reply = json.loads(res.stdout)
            self.assertEqual(reply.get("decision"), "continue")
            self.assertIn("h2-python-subprocess-shell-true", reply.get("reason", ""))

    def _write(self, work: pathlib.Path, rel: str, data: dict) -> None:
        f = work / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(data), encoding="utf-8")

    def test_single_quoted_repo_stop_hook_counts_as_owned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _semgrep_repo(pathlib.Path(td))
            self._write(work, ".claude/settings.json", {"hooks": {"Stop": [{"hooks": [
                {"type": "command", "command": "bash '.claude/hooks/semgrep-guard.sh'; true"}]}]}})
            res = self._stop("claude", work)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_hook_named_outside_the_stop_event_is_not_owned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _semgrep_repo(pathlib.Path(td))
            self._write(work, ".claude/settings.json", {
                "permissions": {"deny": ["Bash(bash hooks/semgrep-runner.sh *)"]},
                "hooks": {"PostToolUse": [{"hooks": [
                    {"type": "command", "command": "bash .claude/hooks/semgrep-guard.sh"}]}]},
            })
            res = self._stop("claude", work)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("h2-python-subprocess-shell-true", res.stderr)

    def test_agy_block_format_stop_hook_counts_as_owned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _semgrep_repo(pathlib.Path(td))
            self._write(work, ".agents/hooks.json", {"harness-stop": {"Stop": [
                {"type": "command", "command": "bash .claude/hooks/agent-hook.sh agy stop .claude/hooks/semgrep-guard.sh"}]}})
            res = self._stop("agy", work)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(res.stdout), {})

    def test_repo_owned_semgrep_guard_skips_global_semgrep(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _semgrep_repo(pathlib.Path(td))
            (work / ".claude").mkdir()
            (work / ".claude" / "settings.json").write_text(
                json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "bash .claude/hooks/semgrep-guard.sh"}]}]}}),
                encoding="utf-8",
            )
            res = self._stop("claude", work)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertNotIn("h2-python-subprocess-shell-true", res.stderr)


class TestGlobalStopLargePayload(unittest.TestCase):
    def test_large_claude_stop_payload_on_clean_repo_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _init_repo_ahead_of_origin(pathlib.Path(td))
            subprocess.run(["git", "-C", str(work), "push", "-q"], check=True)
            payload = json.dumps({"cwd": str(work), "last_assistant_message": "A" * 200_000})
            res = subprocess.run(
                ["bash", str(GLOBAL_HOOK), "claude", "stop"], input=payload, text=True, capture_output=True,
                env={k: v for k, v in os.environ.items() if k != "OUTSIDE_AGENT_PURPOSE"},
            )
            self.assertEqual(res.returncode, 0, res.stderr)


SYSTEM_BASH = pathlib.Path("/bin/bash")


@unittest.skipUnless(SYSTEM_BASH.exists(), "no /bin/bash")
class TestHooksUnderSystemBash(unittest.TestCase):
    """macOS /bin/bash is 3.2; hooks may be started by it rather than a newer bash on PATH."""

    def test_every_hook_parses(self) -> None:
        for hook in sorted((REPO_ROOT / "hooks").glob("*.sh")):
            res = subprocess.run([str(SYSTEM_BASH), "-n", str(hook)], text=True, capture_output=True)
            self.assertEqual(res.returncode, 0, f"{hook.name}: {res.stderr}")

    def test_stop_on_repo_with_own_config_runs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work = _init_repo_ahead_of_origin(pathlib.Path(td))
            subprocess.run(["git", "-C", str(work), "push", "-q"], check=True)
            (work / ".claude").mkdir()
            (work / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
                {"type": "command", "command": "bash .claude/hooks/secret-scan.sh"}]}]}}), encoding="utf-8")
            res = subprocess.run(
                [str(SYSTEM_BASH), str(GLOBAL_HOOK), "claude", "stop"],
                input=json.dumps({"cwd": str(work)}), text=True, capture_output=True,
                env={k: v for k, v in os.environ.items() if k != "OUTSIDE_AGENT_PURPOSE"},
            )
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
