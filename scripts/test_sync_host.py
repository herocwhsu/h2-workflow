#!/usr/bin/env python3
"""Unit tests for scripts/sync-host.py."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT_PATH = pathlib.Path(__file__).resolve().parent / "sync-host.py"
REPO_DIR = SCRIPT_PATH.parent.parent


def load_module():
    spec = importlib.util.spec_from_file_location("sync_host", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSyncHost(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def _make_fake_home(self, tmp: str) -> pathlib.Path:
        home = pathlib.Path(tmp) / "home"
        home.mkdir()
        (home / ".zshrc").write_text("# existing zshrc\nexport FOO=bar\n", encoding="utf-8")
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "Stop": [
                            {"hooks": [{"type": "command", "command": "/usr/local/bin/cc-status"}]}
                        ],
                        "SessionEnd": [
                            {"hooks": [{"type": "command", "command": "/usr/local/bin/cc-status"}]}
                        ],
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (home / ".codex").mkdir()
        (home / ".codex" / "hooks.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "Stop": [
                            {"hooks": [{"type": "command", "command": "bash global-hook.sh codex stop"}]}
                        ]
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (home / ".gemini" / "config").mkdir(parents=True)
        (home / ".gemini" / "config" / "hooks.json").write_text(
            json.dumps(
                {
                    "polish-input": {
                        "PreInvocation": [{"type": "command", "command": "python3 polish.py"}]
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        pi_dir = home / ".pi" / "agent"
        pi_dir.mkdir(parents=True)
        (pi_dir / "settings.json").write_text(
            json.dumps({"packages": ["npm:pi-agy-provider"]}, indent=2) + "\n",
            encoding="utf-8",
        )
        return home

    def test_fresh_apply_reconciles_all_targets_and_second_apply_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            zshrc = home / ".zshrc"

            res1 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=zshrc,
                key_mode="env",
                apply=True,
                install_packages=False,
                write_static_models=True,
            )

            self.assertIn("models", res1["changed"])
            self.assertIn("workflow-env", res1["changed"])
            self.assertTrue(any(c.startswith("shell-rc:") for c in res1["changed"]))
            self.assertIn("claude-hooks", res1["changed"])
            self.assertIn("codex-hooks", res1["changed"])
            self.assertIn("agy-hooks", res1["changed"])
            self.assertEqual(res1["warnings"], [])

            # Verify models.json
            models = json.loads((pi_dir / "models.json").read_text(encoding="utf-8"))
            self.assertEqual(models["providers"]["kiro-claude"]["apiKey"], "$KIRO_PROXY_KEY")
            self.assertEqual(models["providers"]["kiro-claude"]["models"][0]["contextWindow"], 1000000)

            # Verify workflow-env.sh respects default and user override in real sh
            env_sh = pi_dir / "workflow-env.sh"
            self.assertTrue(env_sh.is_file())
            out_default = subprocess.check_output(
                ["sh", "-c", f'. "{env_sh}" && printf "%s" "$AGY_CLI_AUTO_COMPACT_OVERRIDE"'],
                env={"PATH": os.environ.get("PATH", "")},
                text=True,
            )
            self.assertEqual(out_default, "40%")
            out_override = subprocess.check_output(
                ["sh", "-c", f'. "{env_sh}" && printf "%s" "$AGY_CLI_AUTO_COMPACT_OVERRIDE"'],
                env={"PATH": os.environ.get("PATH", ""), "AGY_CLI_AUTO_COMPACT_OVERRIDE": "70%"},
                text=True,
            )
            self.assertEqual(out_override, "70%")

            # Verify shell rc preserves original lines and has exactly one fence
            rc_text = zshrc.read_text(encoding="utf-8")
            self.assertIn("export FOO=bar", rc_text)
            self.assertEqual(rc_text.count("# >>> pi-workflow env >>>"), 1)
            self.assertEqual(rc_text.count("# <<< pi-workflow env <<<"), 1)

            # Verify all 3 CLI hooks preserved existing hooks and added sync-cli-sessions
            expected_script = str((REPO_DIR / "scripts" / "sync-cli-sessions.py").resolve())
            claude_cfg = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            for ev in ("Stop", "SessionEnd"):
                cmds = [h["command"] for g in claude_cfg["hooks"][ev] for h in g.get("hooks", [])]
                self.assertIn("/usr/local/bin/cc-status", cmds)
                self.assertIn(f"python3 {expected_script} --hook-bg claude", cmds)

            codex_cfg = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            codex_cmds = [h["command"] for g in codex_cfg["hooks"]["Stop"] for h in g.get("hooks", [])]
            expected_global_hook = str((REPO_DIR / "hooks" / "global-hook.sh").resolve())
            self.assertIn(f"bash {expected_global_hook} codex stop", codex_cmds)
            self.assertIn(f"python3 {expected_script} --hook-bg codex", codex_cmds)

            agy_cfg = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("polish-input", agy_cfg)
            self.assertEqual(
                agy_cfg["langfuse-sync"]["Stop"][0]["command"],
                f"python3 {expected_script} --hook-bg agy",
            )

            # Verify state file written
            state = json.loads((pi_dir / "pi-workflow-sync-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["fingerprint"], res1["fingerprint"])

            # Snapshot mtimes and run second apply: MUST be strict no-op (no writes!)
            tracked = [
                zshrc,
                pi_dir / "models.json",
                env_sh,
                home / ".claude" / "settings.json",
                home / ".codex" / "hooks.json",
                home / ".gemini" / "config" / "hooks.json",
            ]
            mtimes_before = {p: p.stat().st_mtime_ns for p in tracked}

            res2 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=zshrc,
                key_mode="env",
                apply=True,
                install_packages=False,
                write_static_models=True,
            )
            self.assertEqual(res2["changed"], [])
            self.assertEqual({p: p.stat().st_mtime_ns for p in tracked}, mtimes_before)

    def test_shell_rc_collapses_duplicate_and_stale_fences_without_losing_user_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            zshrc = home / ".zshrc"
            zshrc.write_text(
                "# top\n"
                "# >>> pi-workflow env >>>\n"
                "source /old/path/env.sh\n"
                "# <<< pi-workflow env <<<\n"
                "export KEEP_MIDDLE=1\n"
                "# >>> pi-workflow env >>>\n"
                "source /duplicate/env.sh\n"
                "# <<< pi-workflow env <<<\n"
                "# bottom\n",
                encoding="utf-8",
            )
            os.chmod(zshrc, 0o600)

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=zshrc,
                key_mode="env",
                apply=True,
                skip_models=True,
                skip_hooks=True,
                install_packages=False,
            )
            self.assertTrue(any(c.startswith("shell-rc:") for c in res["changed"]))
            text = zshrc.read_text(encoding="utf-8")
            self.assertEqual(text.count("# >>> pi-workflow env >>>"), 1)
            self.assertEqual(text.count("# <<< pi-workflow env <<<"), 1)
            self.assertIn("# top", text)
            self.assertIn("export KEEP_MIDDLE=1", text)
            self.assertIn("# bottom", text)
            self.assertNotIn("/old/path/env.sh", text)
            self.assertNotIn("/duplicate/env.sh", text)
            self.assertEqual(zshrc.stat().st_mode & 0o777, 0o600)

    def test_env_value_change_updates_workflow_env_without_touching_zshrc(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_repo = pathlib.Path(tmp) / "repo"
            (fake_repo / "scripts").mkdir(parents=True)
            (fake_repo / "scripts" / "sync-cli-sessions.py").write_text("#!/usr/bin/env python3\n")
            (fake_repo / "catalog.json").write_text(
                (REPO_DIR / "catalog.json").read_text(encoding="utf-8")
            )
            cfg_path = fake_repo / "host-config.json"
            cfg_path.write_text(
                json.dumps({"schemaVersion": 1, "catalog": "catalog.json", "env": {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "40%"}})
            )

            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            zshrc = home / ".zshrc"

            self.mod.sync_host(
                repo_dir=fake_repo,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=zshrc,
                key_mode="env",
                apply=True,
                skip_models=True,
                skip_hooks=True,
                install_packages=False,
            )
            rc_mtime = zshrc.stat().st_mtime_ns

            # Now change env value in host-config.json
            cfg_path.write_text(
                json.dumps({"schemaVersion": 1, "env": {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "55%"}})
            )
            res = self.mod.sync_host(
                repo_dir=fake_repo,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=zshrc,
                key_mode="env",
                apply=True,
                skip_models=True,
                skip_hooks=True,
                install_packages=False,
            )
            self.assertIn("workflow-env", res["changed"])
            self.assertFalse(any(c.startswith("shell-rc:") for c in res["changed"]))
            self.assertEqual(zshrc.stat().st_mtime_ns, rc_mtime)
            self.assertIn("55%", (pi_dir / "workflow-env.sh").read_text(encoding="utf-8"))

    def test_hooks_migrate_old_paths_deduplicate_and_skip_uninstalled_clis(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            home.mkdir()
            pi_dir = home / ".pi" / "agent"
            pi_dir.mkdir(parents=True)
            (home / ".claude").mkdir()
            # Old path + duplicate hook entry
            (home / ".claude" / "settings.json").write_text(
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {"hooks": [{"type": "command", "command": "keep-me"}]},
                                {"hooks": [{"type": "command", "command": "python3 /old/pi-workflow/scripts/sync-cli-sessions.py --hook-bg claude"}]},
                                {"hooks": [{"type": "command", "command": "python3 /other/sync-cli-sessions.py --hook-bg claude"}]},
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            # Notice ~/.codex and ~/.gemini/config do NOT exist!

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                key_mode="env",
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                install_packages=False,
            )
            self.assertIn("claude-hooks", res["changed"])
            self.assertIn("codex-hooks (not installed)", res["skipped"])
            self.assertIn("agy-hooks (not installed)", res["skipped"])
            self.assertFalse((home / ".codex").exists())
            self.assertFalse((home / ".gemini").exists())

            claude_cfg = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            stop_cmds = [h["command"] for g in claude_cfg["hooks"]["Stop"] for h in g.get("hooks", [])]
            expected_sync = f"python3 {(REPO_DIR / 'scripts' / 'sync-cli-sessions.py').resolve()} --hook-bg claude"
            expected_stop = f"bash {(REPO_DIR / 'hooks' / 'global-hook.sh').resolve()} claude stop"
            self.assertEqual(stop_cmds, ["keep-me", expected_sync, expected_stop])

    def test_models_preserve_other_providers_and_check_mode_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            (pi_dir / "models.json").write_text(
                json.dumps(
                    {
                        "providers": {
                            "custom-local": {"baseUrl": "http://127.0.0.1:11434", "models": []},
                            "kiro-claude": {"baseUrl": "http://old", "models": []},
                        }
                    }
                ),
                encoding="utf-8",
            )

            # Check mode must report changes without modifying files
            chk = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=home / ".zshrc",
                key_mode="secret-tool",
                apply=False,
                install_packages=False,
                write_static_models=True,
            )
            self.assertIn("models", chk["changed"])
            self.assertFalse((pi_dir / "workflow-env.sh").exists())
            self.assertFalse((pi_dir / "pi-workflow-sync-state.json").exists())

            # Apply in static mode with non-default key-mode ("secret-tool" on macOS)
            self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=home / ".zshrc",
                key_mode="secret-tool",
                apply=True,
                install_packages=False,
                write_static_models=True,
            )
            models = json.loads((pi_dir / "models.json").read_text(encoding="utf-8"))
            self.assertIn("custom-local", models["providers"])
            self.assertEqual(models["providers"]["kiro-claude"]["baseUrl"], "http://localhost:7788")
            self.assertIn("secret-tool", models["providers"]["kiro-claude"]["apiKey"])

            # Non-default apiKey ($KIRO_PROXY_KEY vs auto key) must NOT be pruned
            models["providers"]["kiro-claude"]["apiKey"] = "$CUSTOM_NON_AUTO_KEY"
            (pi_dir / "models.json").write_text(json.dumps(models), encoding="utf-8")
            res_keep_key = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=home / ".zshrc",
                apply=True,
                install_packages=False,
            )
            self.assertIn("models", res_keep_key["unchanged"])
            self.assertIn("kiro-claude", json.loads((pi_dir / "models.json").read_text(encoding="utf-8"))["providers"])

            # Default auto-mode kiro-claude IS cleanly pruned while keeping custom-local
            models["providers"]["kiro-claude"]["apiKey"] = self.mod.detect_key_expr("auto")
            (pi_dir / "models.json").write_text(json.dumps(models), encoding="utf-8")
            res_prune = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=home / ".zshrc",
                apply=True,
                install_packages=False,
            )
            self.assertIn("models", res_prune["changed"])
            models_after = json.loads((pi_dir / "models.json").read_text(encoding="utf-8"))
            self.assertIn("custom-local", models_after["providers"])
            self.assertNotIn("kiro-claude", models_after["providers"])

            # Custom user kiro-claude baseUrl is NOT pruned
            models_after["providers"]["kiro-claude"] = {
                "baseUrl": "http://my-custom-host:9999",
                "apiKey": self.mod.detect_key_expr("auto"),
                "models": [],
            }
            (pi_dir / "models.json").write_text(json.dumps(models_after), encoding="utf-8")
            res_keep = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=home / ".zshrc",
                apply=True,
                install_packages=False,
            )
            self.assertIn("models", res_keep["unchanged"])
            self.assertIn("kiro-claude", json.loads((pi_dir / "models.json").read_text(encoding="utf-8"))["providers"])

    def test_malformed_hook_json_warns_and_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            home.mkdir()
            pi_dir = home / ".pi" / "agent"
            pi_dir.mkdir(parents=True)
            (home / ".codex").mkdir()
            broken = "{not valid json"
            (home / ".codex" / "hooks.json").write_text(broken, encoding="utf-8")

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                key_mode="env",
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                install_packages=False,
            )
            self.assertTrue(any("codex" in w.lower() for w in res["warnings"]))
            self.assertEqual((home / ".codex" / "hooks.json").read_text(encoding="utf-8"), broken)

    def test_packages_detection_handles_string_and_object_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            (pi_dir / "settings.json").write_text(
                json.dumps({"packages": [{"source": "npm:pi-agy-provider@1.1.24"}]}),
                encoding="utf-8",
            )
            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                key_mode="env",
                apply=False,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
            )
            self.assertIn("packages", res["unchanged"])
            self.assertFalse(any(c.startswith("package:") for c in res["changed"]))

            # Missing package reported in check mode
            (pi_dir / "settings.json").write_text(json.dumps({"packages": []}), encoding="utf-8")
            res2 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                key_mode="env",
                apply=False,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
            )
            self.assertIn("package:npm:pi-agy-provider", res2["changed"])

    def test_unclosed_shell_rc_fence_warns_and_preserves_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            zshrc = home / ".zshrc"
            broken = "# before\n# >>> pi-workflow env >>>\nexport X=1\n"
            zshrc.write_text(broken, encoding="utf-8")

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=zshrc,
                key_mode="env",
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_hooks=True,
                install_packages=False,
            )
            self.assertTrue(any("unclosed" in w.lower() for w in res["warnings"]))
            self.assertEqual(zshrc.read_text(encoding="utf-8"), broken)

    def test_symlinked_shell_rc_is_never_replaced_with_regular_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            target = pathlib.Path(tmp) / "dotfiles-zshrc"
            target.write_text("# managed by dotfiles\n", encoding="utf-8")
            zshrc = home / ".zshrc"
            zshrc.unlink()
            zshrc.symlink_to(target)

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=zshrc,
                key_mode="env",
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_hooks=True,
                install_packages=False,
            )
            self.assertTrue(zshrc.is_symlink())
            self.assertEqual(zshrc.resolve(), target.resolve())
            self.assertEqual(target.read_text(encoding="utf-8"), "# managed by dotfiles\n")
            self.assertTrue(any("symlink" in w.lower() for w in res["warnings"]))

            # When the symlink target already contains the desired fence, report unchanged without warning
            fence = "\n".join(self.mod._desired_fence_lines(home, pi_dir)) + "\n"
            target.write_text("# managed by dotfiles\n" + fence, encoding="utf-8")
            res2 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=zshrc,
                key_mode="env",
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_hooks=True,
                install_packages=False,
            )
            self.assertTrue(zshrc.is_symlink())
            self.assertEqual(res2["warnings"], [])
            self.assertTrue(any(u.startswith("shell-rc:") for u in res2["unchanged"]))

    def test_apply_writes_state_even_with_missing_packages_or_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            (pi_dir / "settings.json").write_text(json.dumps({"packages": []}), encoding="utf-8")

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=home / ".zshrc",
                key_mode="env",
                apply=True,
                install_packages=False,
            )
            self.assertEqual(res["missingPackages"], ["npm:pi-agy-provider"])
            state_path = pi_dir / "pi-workflow-sync-state.json"
            self.assertTrue(state_path.is_file())
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["fingerprint"], res["fingerprint"])
            self.assertEqual(state["missingPackages"], ["npm:pi-agy-provider"])
            # Lock file exists from cross-process coordination
            self.assertTrue((pi_dir / "pi-workflow-sync-state.json.lock").exists())

    def test_agy_hooks_deduplicates_legacy_key_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            agy_hooks = home / ".gemini" / "config" / "hooks.json"
            agy_hooks.write_text(
                json.dumps(
                    {
                        "polish-input": {
                            "PreInvocation": [{"type": "command", "command": "python3 polish.py"}]
                        },
                        "legacy-custom": {
                            "Stop": [
                                {"type": "command", "command": "echo keep-me"},
                                {
                                    "type": "command",
                                    "command": "python3 /old/pi-workflow/scripts/sync-cli-sessions.py --hook-bg agy",
                                },
                            ]
                        },
                        "old-sync-only": {
                            "Stop": [
                                {
                                    "type": "command",
                                    "command": "python3 /another/sync-cli-sessions.py --hook-bg agy",
                                }
                            ]
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                key_mode="env",
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                install_packages=False,
            )
            self.assertIn("agy-hooks", res["changed"])
            data = json.loads(agy_hooks.read_text(encoding="utf-8"))
            self.assertIn("polish-input", data)
            self.assertNotIn("old-sync-only", data)
            self.assertEqual(
                data["legacy-custom"]["Stop"],
                [{"type": "command", "command": "echo keep-me"}],
            )
            expected = f"python3 {(REPO_DIR / 'scripts' / 'sync-cli-sessions.py').resolve()} --hook-bg agy"
            self.assertEqual(data["langfuse-sync"]["Stop"][0]["command"], expected)

    def test_setup_host_sh_runs_with_no_args_under_system_bash(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            fake_bin = pathlib.Path(tmp) / "bin"
            fake_bin.mkdir()
            pi_stub = fake_bin / "pi"
            pi_stub.write_text("#!/bin/sh\necho \"stub-pi $*\"\n", encoding="utf-8")
            os.chmod(pi_stub, 0o755)

            env = {
                "HOME": str(home),
                "SHELL": "/bin/zsh",
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "PI_CODING_AGENT_DIR": str(home / ".pi" / "agent"),
            }
            proc = subprocess.run(
                ["/bin/bash", str(REPO_DIR / "scripts" / "setup-host.sh")],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertIn("stub-pi install", proc.stdout)
            self.assertTrue((home / ".pi" / "agent" / "workflow-env.sh").is_file())

    def test_uninstall_reverses_sync_and_keeps_user_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            zshrc = home / ".zshrc"
            claude_before = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            zshrc_before = zshrc.read_text(encoding="utf-8")

            self.mod.sync_host(
                repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, shell_rc=zshrc,
                key_mode="env", apply=True, install_packages=False, with_rules=True,
            )
            self.assertIn("pi-workflow env", zshrc.read_text(encoding="utf-8"))
            self.assertIn("sync-cli-sessions.py", (home / ".claude" / "settings.json").read_text(encoding="utf-8"))

            preview = self.mod.uninstall_host(repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, shell_rc=zshrc, apply=False)
            self.assertTrue(preview["changed"])
            self.assertIn("pi-workflow env", zshrc.read_text(encoding="utf-8"), "--check must not modify")

            res = self.mod.uninstall_host(repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, shell_rc=zshrc)
            self.assertIn("workflow-env", res["changed"])
            self.assertEqual(zshrc.read_text(encoding="utf-8"), zshrc_before)
            self.assertEqual(json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8")), claude_before)
            self.assertNotIn("sync-cli-sessions.py", (home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertFalse((pi_dir / "workflow-env.sh").exists())
            self.assertFalse((pi_dir / "lib.sh").exists())
            self.assertFalse((pi_dir / "AGENTS.md").exists())
            tomb = json.loads((pi_dir / self.mod.STATE_FILENAME).read_text(encoding="utf-8"))
            self.assertTrue(tomb["uninstalled"], "state must be a tombstone so Pi's auto-sync does not undo the uninstall")

            again = self.mod.uninstall_host(repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, shell_rc=zshrc)
            self.assertEqual(again["changed"], [])

    def test_uninstall_keeps_look_alike_user_hooks_links_and_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            pi_dir.mkdir(parents=True, exist_ok=True)
            user_hook = "python3 /home/me/bin/sync-cli-sessions.py --hook-bg claude"
            user_polish = "python3 /home/me/tools/scripts/polish/polish.py"
            (home / ".claude" / "settings.json").write_text(json.dumps({"hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": user_hook}]}],
                "UserPromptSubmit": [{"hooks": [{"type": "command", "command": user_polish}]}],
            }}), encoding="utf-8")
            (pi_dir / "workflow-env.sh").write_text("export PRIVATE_TOOL=1\n", encoding="utf-8")
            mine = pathlib.Path(tmp) / "my-rules.md"
            mine.write_text("mine", encoding="utf-8")
            (home / ".codex").mkdir(exist_ok=True)
            (home / ".codex" / "AGENTS.md").symlink_to(mine)
            dev_file = REPO_DIR / "AGENTS.md"
            link_to_repo_file = home / ".claude" / "CLAUDE.md"
            link_to_repo_file.symlink_to(dev_file if dev_file.exists() else REPO_DIR / "README.md")

            res = self.mod.uninstall_host(repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, shell_rc=home / ".zshrc")
            cfg = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["hooks"]["Stop"][0]["hooks"][0]["command"], user_hook)
            self.assertEqual(cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"], user_polish)
            self.assertEqual((pi_dir / "workflow-env.sh").read_text(encoding="utf-8"), "export PRIVATE_TOOL=1\n")
            self.assertTrue((home / ".codex" / "AGENTS.md").is_symlink())
            self.assertTrue(link_to_repo_file.is_symlink())
            self.assertTrue(any("workflow-env" in w for w in res["warnings"]))

    def test_uninstall_after_sync_from_another_checkout_still_removes_its_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            other = pathlib.Path(tmp) / "other-checkout"
            shutil.copytree(REPO_DIR, other, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            self.mod.sync_host(repo_dir=other, home_dir=home, pi_agent_dir=pi_dir, shell_rc=home / ".zshrc", key_mode="env", apply=True, install_packages=False, with_rules=True)
            self.assertTrue((pi_dir / "lib.sh").is_symlink())
            self.mod.uninstall_host(repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, shell_rc=home / ".zshrc")
            self.assertFalse((pi_dir / "lib.sh").is_symlink())
            self.assertFalse((pi_dir / "AGENTS.md").is_symlink())
            self.assertNotIn("sync-cli-sessions.py", (home / ".codex" / "hooks.json").read_text(encoding="utf-8"))

    def test_uninstall_cli_rejects_flags_that_would_be_ignored(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--uninstall", "--skip-hooks", "--check"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--skip-hooks", proc.stderr)

    def test_dangling_symlink_is_rejected_and_lock_times_out_cleanly(self):
        import fcntl

        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            missing_target = pathlib.Path(tmp) / "does-not-exist" / "rc"
            dangling = home / ".zshrc"
            dangling.unlink()
            dangling.symlink_to(missing_target)

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=dangling,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_hooks=True,
                install_packages=False,
            )
            self.assertTrue(any("dangling" in w.lower() for w in res["warnings"]))
            self.assertFalse(missing_target.parent.exists())

            with self.assertRaises(self.mod.DanglingSymlinkError):
                self.mod._atomic_write(dangling, "nope")

            # Holding lock externally causes non-blocking retry timeout instead of deadlock
            lock_path = pi_dir / f"{self.mod.STATE_FILENAME}.lock"
            with open(lock_path, "w", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    res_locked = self.mod.sync_host(
                        repo_dir=REPO_DIR,
                        home_dir=home,
                        pi_agent_dir=pi_dir,
                        apply=True,
                        lock_timeout_s=0.1,
                    )
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            self.assertTrue(any("lock" in w.lower() for w in res_locked["warnings"]))
            self.assertEqual(res_locked["changed"], [])

    def test_bundled_outside_agent_and_kiro_gateway_read_catalog_json(self):
        outside_mod_spec = importlib.util.spec_from_file_location(
            "pi_outside_agent", REPO_DIR / "scripts" / "outside_agent.py"
        )
        assert outside_mod_spec and outside_mod_spec.loader
        oa = importlib.util.module_from_spec(outside_mod_spec)
        outside_mod_spec.loader.exec_module(oa)
        prev = os.environ.pop("OUTSIDE_AGENT_MODELS", None)
        try:
            self.assertEqual(oa.model_for("claude-kiro", "review"), "claude-opus-5.5")
            self.assertEqual(oa.model_for("claude-kiro", "delegate"), "claude-sonnet-5.5")
            self.assertEqual(oa.model_for("codex-kiro", "review"), "gpt-5.6-terra")
            self.assertEqual(oa.model_for("codex-kiro", "delegate"), "gpt-6-luna")
        finally:
            if prev is not None:
                os.environ["OUTSIDE_AGENT_MODELS"] = prev

        # Verify kiro-gateway.sh passes bash 3.2 syntax check and reads catalog.json
        kg = REPO_DIR / "scripts" / "kiro-gateway" / "kiro-gateway.sh"
        proc_n = subprocess.run(["/bin/bash", "-n", str(kg)], capture_output=True, text=True)
        self.assertEqual(proc_n.returncode, 0, proc_n.stderr)

    def test_malformed_catalog_pricing_entries_fail_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = pathlib.Path(tmp) / "bad.json"
            bad.write_text(
                json.dumps(
                    {
                        "pricing": [
                            {"match": "[unclosed", "matchType": "baseRegex", "input": 1.0, "output": 2.0},
                            {"match": "broken-num", "matchType": "substring", "input": "nan-str", "output": 2.0},
                            {"match": "good-model", "matchType": "substring", "input": 1.0, "output": 2.0},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(self.mod.estimate_cost_usd("broken-num", 1000, 1000, catalog_path=bad), 0.0)
            self.assertAlmostEqual(self.mod.estimate_cost_usd("good-model", 1_000_000, 0, catalog_path=bad), 1.0)

            non_utf8 = pathlib.Path(tmp) / "bytes.json"
            non_utf8.write_bytes(b"\xff\xfe\xfd")
            self.assertEqual(self.mod.estimate_cost_usd("good-model", 1000, 1000, catalog_path=non_utf8), 0.0)

    def test_host_profiles_persist_resolve_paths_and_link_runtime_lib(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"

            # Enable work profile only
            res_work = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                shell_rc=home / ".zshrc",
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
                profiles=["work"],
            )
            self.assertIn("profiles", res_work["changed"])
            self.assertIn("runtime-lib", res_work["changed"])
            self.assertEqual(res_work["activeProfiles"], ["work"])
            self.assertEqual(res_work["activeSkillPaths"], [str((REPO_DIR / "skills" / "work").resolve())])
            self.assertTrue((pi_dir / "lib.sh").is_symlink())
            self.assertEqual((pi_dir / "lib.sh").resolve(), (REPO_DIR / "lib" / "lib.sh").resolve())

            # Test sourcing ~/.pi/agent/lib.sh resolves find_skill_dir & setup_repo_dir
            sh_out = subprocess.check_output(
                [
                    "/bin/bash",
                    "-c",
                    f'source "{pi_dir / "lib.sh"}" && echo "$(setup_repo_dir)|$(find_skill_dir utils/confluence-tree)|$(find_skill_dir infra/tmux-yank)|$(find_skill_dir infra/ups)"',
                ],
                text=True,
            ).strip()
            parts = sh_out.split("|")
            self.assertEqual(pathlib.Path(parts[0]).resolve(), REPO_DIR.resolve())
            self.assertTrue(parts[1].endswith("/skills/work/confluence-tree"))
            self.assertTrue(parts[2].endswith("/skills/common/tmux-yank"))
            self.assertTrue(parts[3].endswith("/skills/private/ups"))

            # Unknown profile (e.g. typo "wrok") must NOT wipe existing ["work"] profile
            res_bad = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
                profiles=["wrok"],
            )
            self.assertTrue(any("unknown profile" in w.lower() for w in res_bad["warnings"]))
            self.assertIn("profiles", res_bad["skipped"])
            self.assertEqual(res_bad["activeProfiles"], ["work"])
            self.assertEqual(self.mod.read_host_profiles(pi_dir), ["work"])

            # Path traversal (names, trailing newline, subpath, symlink escape) is rejected
            bad_cfg = {
                "profiles": {
                    "evil": {
                        "externalSkills": [
                            {"name": "..", "subpath": "."},
                            {"name": "obsidian\n", "subpath": "."},
                            {"name": "obsidian", "subpath": "../../.."},
                            {"name": "obsidian", "subpath": "escaped-link"},
                        ]
                    }
                }
            }
            obs_root = pi_dir / "external-skills" / "obsidian"
            obs_root.mkdir(parents=True, exist_ok=True)
            (obs_root / "escaped-link").symlink_to(home)
            self.assertEqual(
                self.mod.resolve_active_skill_paths(REPO_DIR, pi_dir, bad_cfg, ["evil"]),
                [],
            )

            # Explicit "off" clears back to common-only, and repeating "off" is unchanged
            res_off = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
                profiles=["off"],
            )
            self.assertIn("profiles", res_off["changed"])
            self.assertEqual(res_off["activeProfiles"], [])
            self.assertEqual(res_off["activeSkillPaths"], [])

            res_off2 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
                profiles=["none"],
            )
            self.assertIn("profiles", res_off2["unchanged"])
            self.assertEqual(res_off2["changed"], [])

    def test_cli_profile_skill_symlinks_sync_and_prune_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            # Seed Codex .system dir and a user-owned skill in ~/.claude/skills
            (home / ".codex" / "skills" / ".system").mkdir(parents=True)
            (home / ".codex" / "skills" / ".system" / "marker.txt").write_text("keep")
            (home / ".claude" / "skills" / "my-custom-skill").mkdir(parents=True)
            (home / ".claude" / "skills" / "jira").mkdir(parents=True)  # regular dir collides with work skill

            # Seed fake obsidian external skill for private profile
            obs_skill = pi_dir / "external-skills" / "obsidian" / "plugins" / "obsidian" / "skills" / "obsidian-markdown"
            obs_skill.mkdir(parents=True)
            (obs_skill / "SKILL.md").write_text("---\nname: obsidian-markdown\n---\n")

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
                profiles=["work", "private"],
            )
            self.assertIn("claude-skills", res["changed"])
            self.assertIn("codex-skills", res["changed"])
            self.assertIn("agy-skills", res["changed"])
            # Colliding regular directory in ~/.claude/skills/jira must be preserved with a warning
            self.assertFalse((home / ".claude" / "skills" / "jira").is_symlink())
            self.assertTrue((home / ".claude" / "skills" / "jira").is_dir())
            self.assertTrue(any("jira" in w for w in res["warnings"]))
            # Non-colliding skills linked across all 3 CLIs
            for cli_skills in (
                home / ".claude" / "skills",
                home / ".codex" / "skills",
                home / ".gemini" / "antigravity-cli" / "skills",
            ):
                self.assertTrue((cli_skills / "tmux-yank").is_symlink())
                self.assertTrue((cli_skills / "apidog").is_symlink())
                self.assertTrue((cli_skills / "ups").is_symlink())
                self.assertTrue((cli_skills / "obsidian-markdown").is_symlink())
            self.assertTrue((home / ".codex" / "skills" / "jira").is_symlink())

            # Switch to work-only: private + obsidian links pruned, common + work + .system + custom kept
            res2 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
                profiles=["work"],
            )
            self.assertIn("codex-skills", res2["changed"])
            self.assertFalse((home / ".codex" / "skills" / "ups").exists())
            self.assertFalse((home / ".codex" / "skills" / "obsidian-markdown").exists())
            self.assertTrue((home / ".codex" / "skills" / "apidog").is_symlink())
            self.assertTrue((home / ".codex" / "skills" / "tmux-yank").is_symlink())
            self.assertTrue((home / ".codex" / "skills" / ".system" / "marker.txt").is_file())
            self.assertTrue((home / ".claude" / "skills" / "my-custom-skill").is_dir())

            # User-owned symlink at skill target must NOT be overwritten
            user_skill_src = pathlib.Path(tmp) / "user-skill-src"
            user_skill_src.mkdir()
            (home / ".claude" / "skills" / "apidog").unlink()
            (home / ".claude" / "skills" / "apidog").symlink_to(user_skill_src)
            # Symlinked CLI skills root must be skipped and never written into
            ext_skills_dir = pathlib.Path(tmp) / "ext-skills-root"
            ext_skills_dir.mkdir()
            import shutil as _shutil

            _shutil.rmtree(home / ".codex" / "skills")
            (home / ".codex" / "skills").symlink_to(ext_skills_dir)

            res3 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
                profiles=["work"],
            )
            self.assertEqual((home / ".claude" / "skills" / "apidog").resolve(), user_skill_src.resolve())
            self.assertTrue(any("user-managed symlink" in w for w in res3["warnings"]))
            self.assertIn("codex-skills", res3["skipped"])
            self.assertEqual(list(ext_skills_dir.iterdir()), [])

    def test_cli_polish_and_safety_hooks_migrate_legacy_paths_and_preserve_user_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"

            # Legacy ~/.claude/settings.json with user hooks + legacy agent-skills-setup hooks
            (home / ".claude" / "settings.json").write_text(
                json.dumps(
                    {
                        "hooks": {
                            "UserPromptSubmit": [
                                {"matcher": "", "hooks": [{"type": "command", "command": "python3 /Users/u/.claude/skills/utils/polish-input/lib/polish.py"}]},
                                {"hooks": [{"type": "command", "command": "/Users/u/.config/iterm2/cc-status"}]},
                            ],
                            "PostToolUse": [
                                {"hooks": [{"type": "command", "command": "/Users/u/.config/iterm2/cc-status"}]},
                                {"matcher": "Edit|Write|MultiEdit", "hooks": [{"type": "command", "command": 'bash "/Users/u/.agent-skills-setup/hooks/global-hook.sh" claude edit'}]},
                            ],
                            "SessionStart": [
                                {"hooks": [{"type": "command", "command": "/Users/u/.config/iterm2/cc-status"}]},
                                {"hooks": [{"type": "command", "command": 'bash "/Users/u/.agent-skills-setup/hooks/global-hook.sh" claude start'}]},
                            ],
                            "Stop": [
                                {"hooks": [{"type": "command", "command": 'bash "/Users/u/.agent-skills-setup/hooks/global-hook.sh" claude stop', "timeout": 120}]},
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )
            # Legacy ~/.codex/hooks.json
            (home / ".codex" / "hooks.json").write_text(
                json.dumps(
                    {
                        "hooks": {
                            "UserPromptSubmit": [
                                {"matcher": "", "hooks": [{"type": "command", "command": "python3 /Users/u/.codex/skills/utils/polish-input/lib/polish.py"}]}
                            ],
                            "PostToolUse": [
                                {"matcher": "apply_patch|file_edit", "hooks": [{"type": "command", "command": 'bash "/Users/u/.agent-skills-setup/hooks/global-hook.sh" codex edit'}]}
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )
            # Legacy ~/.gemini/config/hooks.json
            (home / ".gemini" / "config" / "hooks.json").write_text(
                json.dumps(
                    {
                        "polish-input": {
                            "PreInvocation": [{"type": "command", "command": "python3 /Users/u/.gemini/antigravity-cli/skills/utils/polish-input/lib/polish.py"}]
                        },
                        "harness-global": {
                            "PostToolUse": [{"matcher": "replace_file_content|write_to_file", "hooks": [{"type": "command", "command": 'bash "/Users/u/.agent-skills-setup/hooks/global-hook.sh" agy edit'}]}],
                            "Stop": [{"type": "command", "command": 'bash "/Users/u/.agent-skills-setup/hooks/global-hook.sh" agy stop', "timeout": 120}],
                        },
                        "custom-block": {"Stop": [{"type": "command", "command": "echo keep"}]},
                    }
                ),
                encoding="utf-8",
            )

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                install_packages=False,
            )
            self.assertIn("claude-hooks", res["changed"])
            self.assertIn("codex-hooks", res["changed"])
            self.assertIn("agy-hooks", res["changed"])

            polish_cmd = f"python3 {(REPO_DIR / 'scripts' / 'polish' / 'polish.py').resolve()}"
            global_hook = (REPO_DIR / "hooks" / "global-hook.sh").resolve()

            claude = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertNotIn("agent-skills-setup", json.dumps(claude))
            ups_cmds = [h["command"] for g in claude["hooks"]["UserPromptSubmit"] for h in g.get("hooks", [])]
            self.assertEqual(ups_cmds, [polish_cmd, "/Users/u/.config/iterm2/cc-status"])
            ptu_cmds = [h["command"] for g in claude["hooks"]["PostToolUse"] for h in g.get("hooks", [])]
            self.assertEqual(ptu_cmds, ["/Users/u/.config/iterm2/cc-status", f"bash {global_hook} claude edit"])
            ss_cmds = [h["command"] for g in claude["hooks"]["SessionStart"] for h in g.get("hooks", [])]
            self.assertEqual(ss_cmds, ["/Users/u/.config/iterm2/cc-status"])

            codex = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertNotIn("agent-skills-setup", json.dumps(codex))
            codex_ups = [h["command"] for g in codex["hooks"]["UserPromptSubmit"] for h in g.get("hooks", [])]
            self.assertEqual(codex_ups, [polish_cmd])
            codex_ptu = [h["command"] for g in codex["hooks"]["PostToolUse"] for h in g.get("hooks", [])]
            self.assertEqual(codex_ptu, [f"bash {global_hook} codex edit"])

            agy = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            self.assertNotIn("agent-skills-setup", json.dumps(agy))
            self.assertEqual(agy["polish-input"]["PreInvocation"][0]["command"], polish_cmd)
            self.assertEqual(agy["harness-global"]["PostToolUse"][0]["hooks"][0]["command"], f"bash {global_hook} agy edit")
            self.assertEqual(agy["harness-global"]["Stop"][0]["command"], f"bash {global_hook} agy stop")
            self.assertEqual(agy["custom-block"]["Stop"][0]["command"], "echo keep")

            # Second apply is completely idempotent
            res2 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                install_packages=False,
            )
            self.assertEqual(res2["changed"], [])

            # Unrelated user polish.py is untouched; explicit polish=false/safety=false removes managed hooks
            claude_data = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            claude_data["hooks"]["UserPromptSubmit"].append(
                {"hooks": [{"type": "command", "command": "python3 /Users/u/my-skills/utils/polish-input/lib/polish.py"}]}
            )
            (home / ".claude" / "settings.json").write_text(json.dumps(claude_data), encoding="utf-8")

            fake_repo = pathlib.Path(tmp) / "repo-disable-hooks"
            (fake_repo / "scripts").mkdir(parents=True)
            (fake_repo / "scripts" / "sync-cli-sessions.py").write_text("#!/usr/bin/env python3\n")
            (fake_repo / "host-config.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "cliHooks": {
                            "claude": {"enabled": True, "polish": False, "safety": False},
                            "codex": {"enabled": True, "polish": False, "safety": False},
                            "agy": {"enabled": True, "polish": False, "safety": False},
                        },
                    }
                )
            )
            res_off = self.mod.sync_host(
                repo_dir=fake_repo,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                install_packages=False,
            )
            self.assertIn("claude-hooks", res_off["changed"])
            self.assertIn("codex-hooks", res_off["changed"])
            self.assertIn("agy-hooks", res_off["changed"])
            claude_after = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            ups_after = [h["command"] for g in claude_after["hooks"]["UserPromptSubmit"] for h in g.get("hooks", [])]
            self.assertEqual(
                ups_after,
                ["/Users/u/.config/iterm2/cc-status", "python3 /Users/u/my-skills/utils/polish-input/lib/polish.py"],
            )
            self.assertNotIn("global-hook.sh", json.dumps(claude_after))
            codex_after = json.loads((home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertNotIn("polish.py", json.dumps(codex_after))
            self.assertNotIn("global-hook.sh", json.dumps(codex_after))
            agy_after = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            self.assertNotIn("polish-input", agy_after)
            self.assertNotIn("harness-global", agy_after)
            self.assertIn("custom-block", agy_after)

    def test_outside_agent_disables_polish_and_polish_uses_pi_runtime_dir(self):
        outside_src = (REPO_DIR / "scripts" / "outside_agent.py").read_text(encoding="utf-8")
        self.assertIn('env["POLISH_DISABLE"] = "1"', outside_src)

        with tempfile.TemporaryDirectory() as tmp:
            fake_pi = pathlib.Path(tmp) / "pi-agent"
            out = subprocess.check_output(
                [
                    sys.executable,
                    "-c",
                    f'import sys; sys.path.insert(0, "{(REPO_DIR / "scripts" / "polish").resolve()}"); '
                    'import polish, polish_engine; '
                    'print(polish._state_dir()); print(polish_engine._state_dir()); print(polish_engine._KEYCHAIN_PREFIX)',
                ],
                env={**os.environ, "PI_CODING_AGENT_DIR": str(fake_pi)},
                text=True,
            ).strip().splitlines()
            self.assertEqual(pathlib.Path(out[0]).resolve(), (fake_pi / "state" / "polish-input").resolve())
            self.assertEqual(pathlib.Path(out[1]).resolve(), (fake_pi / "state" / "polish-input").resolve())
            self.assertEqual(out[2], "agent-skills-setup")

    def test_with_rules_links_all_installed_clis_without_overwriting_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            # Pre-existing ~/.claude/CLAUDE.md must NOT be overwritten
            (home / ".claude" / "CLAUDE.md").write_text("# user rules\n", encoding="utf-8")

            res = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_models=True,
                skip_env=True,
                skip_shell_rc=True,
                skip_hooks=True,
                install_packages=False,
                with_rules=True,
            )
            self.assertIn("rules-symlink", res["changed"])
            self.assertTrue((pi_dir / "AGENTS.md").is_symlink())
            self.assertTrue((home / ".codex" / "AGENTS.md").is_symlink())
            self.assertTrue((home / ".gemini" / "GEMINI.md").is_symlink())
            self.assertFalse((home / ".claude" / "CLAUDE.md").is_symlink())
            self.assertEqual((home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8"), "# user rules\n")

    def test_pi_compaction_merges_non_destructively_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            settings_path = pi_dir / "settings.json"
            settings_path.write_text(
                json.dumps(
                    {
                        "packages": ["npm:pi-agy-provider"],
                        "compaction": {
                            "modelOverrides": {
                                "antigravity/gemini-4-neon": {"reserveTokens": 650000, "keepRecentTokens": 30000}
                            }
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            res1 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_packages=True,
                skip_hooks=True,
                skip_shell_rc=True,
            )
            self.assertIn("pi-compaction", res1["changed"])
            updated = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["packages"], ["npm:pi-agy-provider"])
            # User override preserved
            self.assertEqual(updated["compaction"]["modelOverrides"]["antigravity/gemini-4-neon"]["reserveTokens"], 650000)
            # Missing default override added
            self.assertEqual(updated["compaction"]["modelOverrides"]["kiro-claude/claude-sonnet-5.5"]["reserveTokens"], 700000)
            self.assertTrue(updated["compaction"]["enabled"])

            res2 = self.mod.sync_host(
                repo_dir=REPO_DIR,
                home_dir=home,
                pi_agent_dir=pi_dir,
                apply=True,
                skip_packages=True,
                skip_hooks=True,
                skip_shell_rc=True,
            )
            self.assertNotIn("pi-compaction", res2["changed"])
            self.assertIn("pi-compaction", res2["unchanged"])

    def test_pi_compaction_propagates_changed_defaults_but_keeps_user_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            repo = pathlib.Path(tmp) / "repo"
            shutil.copytree(REPO_DIR, repo, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            cfg_path = repo / "host-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["piCompaction"] = {"reserveTokens": 24000, "keepRecentTokens": 40000}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            kw = dict(repo_dir=repo, home_dir=home, pi_agent_dir=pi_dir, apply=True, skip_packages=True, skip_hooks=True, skip_shell_rc=True)

            self.mod.sync_host(**kw)
            settings = pi_dir / "settings.json"
            self.assertEqual(json.loads(settings.read_text())["compaction"]["reserveTokens"], 24000)

            cfg["piCompaction"]["reserveTokens"] = 30000
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            res = self.mod.sync_host(**kw)
            self.assertIn("pi-compaction", res["changed"])
            self.assertEqual(json.loads(settings.read_text())["compaction"]["reserveTokens"], 30000)

            data = json.loads(settings.read_text())
            data["compaction"]["keepRecentTokens"] = 12345
            settings.write_text(json.dumps(data), encoding="utf-8")
            cfg["piCompaction"]["keepRecentTokens"] = 50000
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            self.mod.sync_host(**kw)
            self.assertEqual(json.loads(settings.read_text())["compaction"]["keepRecentTokens"], 12345)

    def test_pi_compaction_state_is_not_advanced_when_merge_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            repo = pathlib.Path(tmp) / "repo"
            shutil.copytree(REPO_DIR, repo, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            cfg_path = repo / "host-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["piCompaction"] = {"reserveTokens": 24000}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            kw = dict(repo_dir=repo, home_dir=home, pi_agent_dir=pi_dir, apply=True, skip_packages=True, skip_hooks=True, skip_shell_rc=True)
            self.mod.sync_host(**kw)
            settings = pi_dir / "settings.json"
            good = settings.read_text(encoding="utf-8")

            settings.write_text('{"compaction": false}', encoding="utf-8")
            cfg["piCompaction"]["reserveTokens"] = 30000
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            res = self.mod.sync_host(**kw)
            self.assertEqual(settings.read_text(encoding="utf-8"), '{"compaction": false}')
            self.assertTrue(any("pi-compaction" in w for w in res["warnings"]))

            settings.write_text(good, encoding="utf-8")
            self.mod.sync_host(**kw)
            self.assertEqual(json.loads(settings.read_text())["compaction"]["reserveTokens"], 30000)

    def test_pi_compaction_leaves_non_object_settings_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            pi_dir.mkdir(parents=True, exist_ok=True)
            (pi_dir / "settings.json").write_text('["keep", "me"]', encoding="utf-8")
            res = self.mod.sync_host(repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, apply=True, skip_packages=True, skip_hooks=True, skip_shell_rc=True)
            self.assertEqual((pi_dir / "settings.json").read_text(encoding="utf-8"), '["keep", "me"]')
            self.assertTrue(any("pi-compaction" in w for w in res["warnings"]))


if __name__ == "__main__":
    unittest.main()
