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
import unittest.mock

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
        patcher = unittest.mock.patch.dict(os.environ, {"H2_WORKFLOW_SKIP_RUNTIME_VENV": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def test_cli_refuses_dev_checkout_unless_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            agent = home / '.pi' / 'agent'
            installed = (agent / 'git/github.com/herocwhsu/h2-workflow').resolve()
            installed.mkdir(parents=True)
            (agent / 'settings.json').write_text(json.dumps({'packages': ['git:github.com/herocwhsu/h2-workflow']}))
            state = agent / 'h2-workflow-sync-state.json'
            state.write_text('unchanged')
            env = dict(os.environ, HOME=str(home), PI_CODING_AGENT_DIR=str(agent))
            cmd = [sys.executable, str(SCRIPT_PATH), '--apply', '--skip-models', '--skip-env', '--skip-shell-rc', '--skip-hooks', '--skip-packages']
            refused = subprocess.run(cmd, env=env, text=True, capture_output=True)
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertIn(f'not the installed h2-workflow package ({installed})', refused.stderr)
            self.assertEqual(state.read_text(), 'unchanged')
            allowed = subprocess.run(cmd + ['--repo-dir', str(REPO_DIR)], env=env, text=True, capture_output=True)
            self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_cli_allows_missing_or_matching_local_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            agent = home / '.pi' / 'agent'
            env = dict(os.environ, HOME=str(home), PI_CODING_AGENT_DIR=str(agent))
            cmd = [sys.executable, str(SCRIPT_PATH), '--apply', '--skip-models', '--skip-env', '--skip-shell-rc', '--skip-hooks', '--skip-packages']
            for packages in ([], [str(REPO_DIR)]):
                (agent / 'settings.json').write_text(json.dumps({'packages': packages}))
                result = subprocess.run(cmd, env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)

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
            self.assertEqual(rc_text.count("# >>> h2-workflow env >>>"), 1)
            self.assertEqual(rc_text.count("# <<< h2-workflow env <<<"), 1)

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
            state = json.loads((pi_dir / "h2-workflow-sync-state.json").read_text(encoding="utf-8"))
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
                "# >>> h2-workflow env >>>\n"
                "source /old/path/env.sh\n"
                "# <<< h2-workflow env <<<\n"
                "export KEEP_MIDDLE=1\n"
                "# >>> h2-workflow env >>>\n"
                "source /duplicate/env.sh\n"
                "# <<< h2-workflow env <<<\n"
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
            self.assertEqual(text.count("# >>> h2-workflow env >>>"), 1)
            self.assertEqual(text.count("# <<< h2-workflow env <<<"), 1)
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
                                {"hooks": [{"type": "command", "command": "python3 /old/h2-workflow/scripts/sync-cli-sessions.py --hook-bg claude"}]},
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
            self.assertFalse((pi_dir / "h2-workflow-sync-state.json").exists())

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
            self.assertIn("/bin/agent-cred get kiro-gateway proxy-key", models["providers"]["kiro-claude"]["apiKey"])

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
            models["providers"]["kiro-claude"]["apiKey"] = self.mod.detect_key_expr("auto", pi_dir.resolve())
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
                "apiKey": self.mod.detect_key_expr("auto", pi_dir.resolve()),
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

    def test_prune_also_removes_managed_entries_written_with_any_legacy_key_expression(self):
        for old_expr in self.mod.LEGACY_KEY_EXPRS:
            with self.subTest(expr=old_expr), tempfile.TemporaryDirectory() as tmp:
                home = self._make_fake_home(tmp)
                pi_dir = home / ".pi" / "agent"
                catalog = json.loads((REPO_DIR / "catalog.json").read_text(encoding="utf-8"))
                base = catalog["providers"]["kiro-claude"]["baseUrl"]
                (pi_dir / "models.json").write_text(
                    json.dumps({"providers": {"kiro-claude": {"baseUrl": base, "apiKey": old_expr, "models": []}}}),
                    encoding="utf-8",
                )
                res = self.mod.sync_host(
                    repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir,
                    shell_rc=home / ".zshrc", apply=True, install_packages=False,
                )
                self.assertIn("models", res["changed"])
                self.assertNotIn("kiro-claude", json.loads((pi_dir / "models.json").read_text(encoding="utf-8"))["providers"])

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
            broken = "# before\n# >>> h2-workflow env >>>\nexport X=1\n"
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
            state_path = pi_dir / "h2-workflow-sync-state.json"
            self.assertTrue(state_path.is_file())
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["fingerprint"], res["fingerprint"])
            self.assertEqual(state["missingPackages"], ["npm:pi-agy-provider"])
            # Lock file exists from cross-process coordination
            self.assertTrue((pi_dir / "h2-workflow-sync-state.json.lock").exists())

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
                                    "command": "python3 /old/h2-workflow/scripts/sync-cli-sessions.py --hook-bg agy",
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

    def test_catalog_import_does_not_eagerly_load_other_host_sync_modules(self):
        env = dict(os.environ, PYTHONPATH=str(REPO_DIR / "scripts"))
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import host_sync.catalog; "
                "loaded = sorted(m for m in sys.modules if m.startswith('host_sync.')); "
                "assert loaded == ['host_sync.catalog'], loaded",
            ],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_host_sync_lazy_exports_resolve_all_symbols(self):
        import host_sync
        for name in host_sync.__all__:
            self.assertTrue(hasattr(host_sync, name), name)
            self.assertIn(name, dir(host_sync))

    def test_setup_host_suggests_init_only_without_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            agent = home / ".pi" / "agent"
            fake_bin = pathlib.Path(tmp) / "bin"
            fake_bin.mkdir()
            pi_stub = fake_bin / "pi"
            pi_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            pi_stub.chmod(0o755)
            env = dict(os.environ, HOME=str(home), PI_CODING_AGENT_DIR=str(agent),
                       PATH=f"{fake_bin}:{os.environ['PATH']}", H2_WORKFLOW_SKIP_RUNTIME_VENV="1")
            cmd = ["/bin/bash", str(REPO_DIR / "scripts" / "setup-host.sh"), "--skip-models", "--skip-env", "--skip-shell-rc", "--skip-hooks", "--skip-packages"]
            for config, legacy, expected in [
                (None, False, True),
                ({"profiles": ["work"]}, False, True),
                ({"outsideAgents": []}, False, False),
                ({}, True, False),
            ]:
                with self.subTest(config=config, legacy=legacy):
                    local = agent / "host-local.json"
                    conf = agent / "outside-agents.conf"
                    local.unlink(missing_ok=True)
                    conf.unlink(missing_ok=True)
                    if config is not None:
                        local.write_text(json.dumps(config))
                    if legacy:
                        conf.write_text("agy\n")
                    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual("outside-agent.sh init" in proc.stdout, expected, proc.stdout)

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
                "H2_WORKFLOW_SKIP_RUNTIME_VENV": "1",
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
            self.assertIn("h2-workflow env", zshrc.read_text(encoding="utf-8"))
            self.assertIn("sync-cli-sessions.py", (home / ".claude" / "settings.json").read_text(encoding="utf-8"))

            preview = self.mod.uninstall_host(repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, shell_rc=zshrc, apply=False)
            self.assertTrue(preview["changed"])
            self.assertIn("h2-workflow env", zshrc.read_text(encoding="utf-8"), "--check must not modify")

            res = self.mod.uninstall_host(repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, shell_rc=zshrc)
            self.assertIn("workflow-env", res["changed"])
            self.assertEqual(zshrc.read_text(encoding="utf-8"), zshrc_before)
            self.assertEqual(json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8")), claude_before)
            self.assertNotIn("sync-cli-sessions.py", (home / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertFalse((pi_dir / "workflow-env.sh").exists())
            self.assertFalse((pi_dir / "lib.sh").exists())
            self.assertFalse((pi_dir / "bin" / "agent-cred").exists())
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
        sys.path.insert(0, str(REPO_DIR / "scripts"))
        try:
            from outside_agents import catalog as oa
        finally:
            sys.path.remove(str(REPO_DIR / "scripts"))
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "catalog.json"
            path.write_text(json.dumps({"outsideAgents": {
                "kiro-gw:claude": {"better": "claude-test-better", "normal": "claude-test-normal"},
                "kiro-gw:gpt": {"better": "gpt-test-better", "normal": "gpt-test-normal"},
            }}))
            with unittest.mock.patch.dict(os.environ, {"OUTSIDE_AGENT_MODELS": str(path)}):
                self.assertEqual(oa.model_for("claude-kiro", "review"), "claude-test-better")
                self.assertEqual(oa.model_for("claude-kiro", "delegate"), "claude-test-normal")
                self.assertEqual(oa.model_for("codex-kiro", "review"), "gpt-test-better")
                self.assertEqual(oa.model_for("codex-kiro", "delegate"), "gpt-test-normal")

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
        outside_src = (REPO_DIR / "scripts" / "outside_agents" / "runner.py").read_text(encoding="utf-8")
        self.assertIn('env["POLISH_DISABLE"] = "1"', outside_src)

        with tempfile.TemporaryDirectory() as tmp:
            fake_pi = pathlib.Path(tmp) / "pi-agent"
            out = subprocess.check_output(
                [
                    sys.executable,
                    "-c",
                    f'import sys; sys.path.insert(0, "{(REPO_DIR / "scripts" / "polish").resolve()}"); '
                    'import polish, polish_engine; '
                    'print(polish._state_dir()); print(polish_engine._state_dir()); print(polish_engine._LEGACY_RUNTIME_ID)',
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

    def _old_install(self, tmp):
        old = pathlib.Path(tmp) / "old-clone" / "pi-workflow"
        (old / "skills" / "common" / "tmux-yank").mkdir(parents=True)
        (old / "skills" / "common" / "tmux-yank" / "SKILL.md").write_text("---\nname: tmux-yank\n---\n")
        (old / "skills" / "common" / "retired-skill").mkdir(parents=True)
        (old / "templates").mkdir()
        (old / "templates" / "AGENTS.md").write_text("old rules\n")
        return old

    def test_links_into_a_renamed_pi_workflow_clone_are_repointed_or_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            old = self._old_install(tmp)
            for cli_skills in (home / ".claude" / "skills", home / ".codex" / "skills"):
                cli_skills.mkdir(parents=True, exist_ok=True)
                (cli_skills / "tmux-yank").symlink_to(old / "skills" / "common" / "tmux-yank")
                (cli_skills / "retired-skill").symlink_to(old / "skills" / "common" / "retired-skill")
            (home / ".claude" / "skills" / "mine").symlink_to(pathlib.Path(tmp))
            res = self.mod.sync_host(
                repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir, apply=True,
                skip_models=True, skip_env=True, skip_shell_rc=True, skip_hooks=True,
                install_packages=False,
            )
            for cli_skills in (home / ".claude" / "skills", home / ".codex" / "skills"):
                self.assertEqual((cli_skills / "tmux-yank").resolve(), (REPO_DIR / "skills" / "common" / "tmux-yank").resolve())
                self.assertFalse((cli_skills / "retired-skill").is_symlink())
            self.assertTrue((home / ".claude" / "skills" / "mine").is_symlink())
            self.assertFalse(any("tmux-yank" in w and "user-managed" in w for w in res["warnings"]))

    def test_rules_links_into_a_renamed_pi_workflow_clone_are_repointed_but_foreign_ones_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            old = self._old_install(tmp)
            (home / ".claude" / "CLAUDE.md").symlink_to(old / "templates" / "AGENTS.md")
            (home / ".codex" / "AGENTS.md").symlink_to(pathlib.Path(tmp) / "my-rules.md")
            kwargs = dict(
                repo_dir=REPO_DIR, home_dir=home, pi_agent_dir=pi_dir,
                skip_models=True, skip_env=True, skip_shell_rc=True, skip_hooks=True,
                install_packages=False, with_rules=True,
            )
            check = self.mod.sync_host(apply=False, **kwargs)
            self.assertIn("rules-symlink", check["changed"])
            self.assertEqual((home / ".claude" / "CLAUDE.md").resolve(), (old / "templates" / "AGENTS.md").resolve())
            self.mod.sync_host(apply=True, **kwargs)
            self.assertEqual((home / ".claude" / "CLAUDE.md").resolve(), (REPO_DIR / "templates" / "AGENTS.md").resolve())
            self.assertEqual(os.readlink(home / ".codex" / "AGENTS.md"), str(pathlib.Path(tmp) / "my-rules.md"))
            again = self.mod.sync_host(apply=True, **kwargs)
            self.assertIn("rules-symlink", again["unchanged"])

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

    def test_pi_compaction_removes_stale_model_override_but_keeps_user_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            repo = pathlib.Path(tmp) / "repo"
            shutil.copytree(REPO_DIR, repo, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            cfg_path = repo / "host-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["piCompaction"] = {
                "enabled": True,
                "reserveTokens": 24000,
                "modelOverrides": {
                    "antigravity/gemini-4-neon": {"reserveTokens": 700000, "keepRecentTokens": 40000},
                    "antigravity/gemini-4-hydrogen": {"reserveTokens": 700000, "keepRecentTokens": 40000},
                    "kiro-claude/claude-sonnet-5.5": {"reserveTokens": 700000, "keepRecentTokens": 40000},
                },
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            kw = dict(repo_dir=repo, home_dir=home, pi_agent_dir=pi_dir, skip_packages=True, skip_hooks=True, skip_shell_rc=True)

            self.mod.sync_host(apply=True, **kw)
            settings = pi_dir / "settings.json"
            data = json.loads(settings.read_text(encoding="utf-8"))
            # User customizes hydrogen and adds their own model override
            data["compaction"]["modelOverrides"]["antigravity/gemini-4-hydrogen"]["reserveTokens"] = 650000
            data["compaction"]["modelOverrides"]["custom/user-model"] = {"reserveTokens": 50000}
            settings.write_text(json.dumps(data), encoding="utf-8")

            # Remove both antigravity overrides from host-config.json
            del cfg["piCompaction"]["modelOverrides"]["antigravity/gemini-4-neon"]
            del cfg["piCompaction"]["modelOverrides"]["antigravity/gemini-4-hydrogen"]
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            # Dry-run check mode detects pending removal without mutating settings or state
            state_path = pi_dir / "h2-workflow-sync-state.json"
            settings_before = settings.read_bytes()
            state_before = state_path.read_bytes()
            check_res = self.mod.sync_host(apply=False, **kw)
            self.assertIn("pi-compaction", check_res["changed"])
            self.assertTrue(check_res["needsReload"])
            self.assertEqual(settings.read_bytes(), settings_before)
            self.assertEqual(state_path.read_bytes(), state_before)

            # Apply deletes untouched neon, preserves user-edited hydrogen, user-added model, and kept kiro-claude
            res = self.mod.sync_host(apply=True, **kw)
            self.assertIn("pi-compaction", res["changed"])
            ov = json.loads(settings.read_text(encoding="utf-8"))["compaction"]["modelOverrides"]
            self.assertNotIn("antigravity/gemini-4-neon", ov)
            self.assertEqual(ov["antigravity/gemini-4-hydrogen"]["reserveTokens"], 650000)
            self.assertEqual(ov["custom/user-model"]["reserveTokens"], 50000)
            self.assertEqual(ov["kiro-claude/claude-sonnet-5.5"]["reserveTokens"], 700000)

            res2 = self.mod.sync_host(apply=True, **kw)
            self.assertNotIn("pi-compaction", res2["changed"])
            self.assertIn("pi-compaction", res2["unchanged"])

    def test_pi_compaction_removes_entire_model_overrides_map_and_top_level_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            repo = pathlib.Path(tmp) / "repo"
            shutil.copytree(REPO_DIR, repo, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            cfg_path = repo / "host-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["piCompaction"] = {
                "enabled": True,
                "reserveTokens": 24000,
                "keepRecentTokens": 40000,
                "modelOverrides": {
                    "antigravity/gemini-4-neon": {"reserveTokens": 700000, "keepRecentTokens": 40000},
                },
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            kw = dict(repo_dir=repo, home_dir=home, pi_agent_dir=pi_dir, apply=True, skip_packages=True, skip_hooks=True, skip_shell_rc=True)

            self.mod.sync_host(**kw)
            settings = pi_dir / "settings.json"
            data = json.loads(settings.read_text(encoding="utf-8"))
            # User edits keepRecentTokens; reserveTokens and neon stay at managed defaults
            data["compaction"]["keepRecentTokens"] = 12345
            settings.write_text(json.dumps(data), encoding="utf-8")

            # Remove reserveTokens, keepRecentTokens, and empty modelOverrides
            cfg["piCompaction"] = {"enabled": True, "modelOverrides": {}}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            res = self.mod.sync_host(**kw)
            self.assertIn("pi-compaction", res["changed"])
            comp = json.loads(settings.read_text(encoding="utf-8"))["compaction"]
            self.assertEqual(comp, {"enabled": True, "keepRecentTokens": 12345})
            self.assertNotIn("modelOverrides", comp)

            # Idempotent afterward (including when modelOverrides key is omitted altogether)
            cfg["piCompaction"] = {"enabled": True}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            res2 = self.mod.sync_host(**kw)
            self.assertNotIn("pi-compaction", res2["changed"])
            self.assertIn("pi-compaction", res2["unchanged"])

    def test_pi_compaction_removes_entire_block_and_preserves_state_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            repo = pathlib.Path(tmp) / "repo"
            shutil.copytree(REPO_DIR, repo, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            cfg_path = repo / "host-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["piCompaction"] = {
                "enabled": True,
                "reserveTokens": 24000,
                "modelOverrides": {
                    "antigravity/gemini-4-neon": {"reserveTokens": 700000, "keepRecentTokens": 40000},
                },
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            kw = dict(repo_dir=repo, home_dir=home, pi_agent_dir=pi_dir, apply=True, skip_packages=True, skip_hooks=True, skip_shell_rc=True)

            self.mod.sync_host(**kw)
            settings = pi_dir / "settings.json"
            good_settings = settings.read_text(encoding="utf-8")

            # Remove piCompaction completely while settings.json has malformed compaction
            state_path = pi_dir / "h2-workflow-sync-state.json"
            del cfg["piCompaction"]
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            settings.write_text('{"compaction": false}', encoding="utf-8")
            warn_res = self.mod.sync_host(**kw)
            self.assertTrue(any("pi-compaction" in w for w in warn_res["warnings"]))
            self.assertEqual(settings.read_text(encoding="utf-8"), '{"compaction": false}')
            self.assertIn("piCompaction", json.loads(state_path.read_text(encoding="utf-8")))

            # Restore valid settings; preserved state still allows removing stale managed keys
            settings.write_text(good_settings, encoding="utf-8")
            res = self.mod.sync_host(**kw)
            self.assertIn("pi-compaction", res["changed"])
            self.assertNotIn("compaction", json.loads(settings.read_text(encoding="utf-8")))
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("piCompaction", state)

            # Subsequent sync has nothing left to reconcile
            res2 = self.mod.sync_host(**kw)
            self.assertNotIn("pi-compaction", res2["changed"])

    def test_pi_compaction_removes_entire_block_but_keeps_user_and_preexisting_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            pi_dir.mkdir(parents=True, exist_ok=True)
            settings = pi_dir / "settings.json"
            # User already configured reserveTokens=24000 matching the later host-config default
            settings.write_text(
                json.dumps(
                    {
                        "packages": ["npm:custom-pkg"],
                        "compaction": {
                            "reserveTokens": 24000,
                            "modelOverrides": {"custom/user-model": {"reserveTokens": 50000}},
                        },
                    }
                ),
                encoding="utf-8",
            )
            repo = pathlib.Path(tmp) / "repo"
            shutil.copytree(REPO_DIR, repo, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            cfg_path = repo / "host-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["piCompaction"] = {
                "enabled": True,
                "reserveTokens": 24000,
                "keepRecentTokens": 40000,
                "modelOverrides": {
                    "antigravity/gemini-4-neon": {"reserveTokens": 700000, "keepRecentTokens": 40000},
                },
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            kw = dict(repo_dir=repo, home_dir=home, pi_agent_dir=pi_dir, apply=True, skip_packages=True, skip_hooks=True, skip_shell_rc=True)

            self.mod.sync_host(**kw)
            data = json.loads(settings.read_text(encoding="utf-8"))
            data["compaction"]["keepRecentTokens"] = 12345
            settings.write_text(json.dumps(data), encoding="utf-8")

            del cfg["piCompaction"]
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            res = self.mod.sync_host(**kw)
            self.assertIn("pi-compaction", res["changed"])
            after = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(after["packages"], ["npm:custom-pkg"])
            # Pre-existing reserveTokens=24000, user-edited keepRecentTokens, and user override all survive;
            # sync-written enabled and neon override are deleted.
            self.assertEqual(
                after["compaction"],
                {
                    "reserveTokens": 24000,
                    "keepRecentTokens": 12345,
                    "modelOverrides": {"custom/user-model": {"reserveTokens": 50000}},
                },
            )

    def test_pi_compaction_malformed_config_or_overrides_fails_closed_and_keeps_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._make_fake_home(tmp)
            pi_dir = home / ".pi" / "agent"
            repo = pathlib.Path(tmp) / "repo"
            shutil.copytree(REPO_DIR, repo, ignore=shutil.ignore_patterns(".git", "node_modules", "__pycache__"))
            cfg_path = repo / "host-config.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["piCompaction"] = {
                "enabled": True,
                "modelOverrides": {
                    "antigravity/gemini-4-neon": {"reserveTokens": 700000, "keepRecentTokens": 40000},
                },
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            kw = dict(repo_dir=repo, home_dir=home, pi_agent_dir=pi_dir, apply=True, skip_packages=True, skip_hooks=True, skip_shell_rc=True)

            self.mod.sync_host(**kw)
            settings = pi_dir / "settings.json"
            state_path = pi_dir / "h2-workflow-sync-state.json"
            good_settings = settings.read_text(encoding="utf-8")

            for bad_comp in (
                "bad",
                {"enabled": True, "modelOverrides": []},
                {"enabled": True, "modelOverrides": {"antigravity/gemini-4-neon": 700000}},
            ):
                cfg["piCompaction"] = bad_comp
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                res = self.mod.sync_host(**kw)
                self.assertTrue(any("pi-compaction" in w for w in res["warnings"]), f"expected warning for {bad_comp!r}")
                self.assertEqual(settings.read_text(encoding="utf-8"), good_settings)
                self.assertIn("piCompaction", json.loads(state_path.read_text(encoding="utf-8")))

            # Malformed settings.json compaction.modelOverrides also fails closed and preserves state
            cfg["piCompaction"] = {"enabled": True}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            settings.write_text(json.dumps({"compaction": {"enabled": True, "modelOverrides": []}}), encoding="utf-8")
            res_bad_settings = self.mod.sync_host(**kw)
            self.assertTrue(any("pi-compaction" in w for w in res_bad_settings["warnings"]))
            self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["compaction"]["modelOverrides"], [])
            self.assertIn("piCompaction", json.loads(state_path.read_text(encoding="utf-8")))

            # Once settings.json is valid again, stale neon override is cleanly deleted
            settings.write_text(good_settings, encoding="utf-8")
            res_ok = self.mod.sync_host(**kw)
            self.assertIn("pi-compaction", res_ok["changed"])
            self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["compaction"], {"enabled": True})


class TestKeyExpression(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agent = pathlib.Path(self.tmp.name) / "my agent"
        self.agent.mkdir()
        empty = pathlib.Path(self.tmp.name) / "empty-path"
        empty.mkdir()
        patcher = unittest.mock.patch.dict(os.environ, {"PATH": str(empty), "PI_CODING_AGENT_DIR": str(self.agent)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_expression_quotes_an_agent_dir_with_spaces_and_runs(self):
        expr = self.mod.detect_key_expr("keychain")
        self.assertTrue(expr.startswith("!"))
        bin_dir = self.agent / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "agent-cred"
        stub.write_text('#!/bin/sh\nprintf "%s" "$*"\n')
        stub.chmod(0o755)
        out = subprocess.check_output(["/bin/sh", "-c", expr[1:]], text=True)
        self.assertEqual(out, "get kiro-gateway proxy-key")

    def test_auto_uses_the_resolver_on_a_host_with_no_keychain_tool_once_a_key_is_in_credentials_json(self):
        self.assertEqual(self.mod.detect_key_expr("auto"), "$KIRO_PROXY_KEY")
        (self.agent / "credentials.json").write_text("{}")
        self.assertIn("agent-cred", self.mod.detect_key_expr("auto"))

    def test_the_target_agent_dir_wins_over_the_callers_environment(self):
        other = pathlib.Path(self.tmp.name) / "other"
        self.assertIn(str(other), self.mod.detect_key_expr("keychain", agent_dir=other))


class TestLegacyRuntime(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        patcher = unittest.mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("H2_WORKFLOW_SKIP_RUNTIME_VENV", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name) / "home"
        self.pi = self.home / ".pi" / "agent"
        self.legacy = self.home / ".agent-skills-setup"
        self.pi.mkdir(parents=True)

    def _sync(self, **kw):
        base = dict(
            repo_dir=REPO_DIR, home_dir=self.home, pi_agent_dir=self.pi, apply=True,
            skip_models=True, skip_env=True, skip_shell_rc=True, skip_hooks=True,
            skip_packages=True, install_packages=False,
        )
        base.update(kw)
        return self.mod.sync_host(**base)

    def test_legacy_files_are_copied_once_and_never_overwrite_or_delete(self):
        self.legacy.mkdir()
        (self.legacy / "config.sh").write_text("GEMINI_USER=a\n")
        (self.legacy / "outside-agents.conf").write_text("agy\n")
        (self.legacy / "credentials.json").write_text("{}")
        (self.legacy / "credentials.json").chmod(0o600)
        (self.pi / "outside-agents.conf").write_text("claude\n")

        res = self._sync()

        self.assertIn("legacy-runtime", res["changed"])
        self.assertEqual((self.pi / "config.sh").read_text(), "GEMINI_USER=a\n")
        self.assertEqual((self.pi / "outside-agents.conf").read_text(), "claude\n")
        self.assertEqual((self.pi / "credentials.json").stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.legacy / "config.sh").exists())
        self.assertIn("legacy-runtime", self._sync()["unchanged"])

    def test_check_mode_reports_but_copies_nothing(self):
        self.legacy.mkdir()
        (self.legacy / "config.sh").write_text("X=1\n")
        res = self._sync(apply=False)
        self.assertIn("legacy-runtime", res["changed"])
        self.assertFalse((self.pi / "config.sh").exists())

    def test_no_legacy_dir_is_a_noop(self):
        res = self._sync()
        self.assertIn("legacy-runtime", res["unchanged"])
        self.assertFalse((self.pi / "config.sh").exists())

    def test_runtime_venv_is_built_from_pinned_requirements_and_rebuilt_only_on_change(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            if "venv" in cmd:
                py = pathlib.Path(cmd[-1]) / "bin" / "python"
                py.parent.mkdir(parents=True, exist_ok=True)
                py.write_text("")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        import host_sync.runtime as rt
        orig = rt.subprocess.run
        rt.subprocess.run = fake_run
        self.addCleanup(setattr, rt.subprocess, "run", orig)

        res = self._sync(install_packages=True)
        self.assertIn("runtime-venv", res["changed"])
        self.assertTrue(any("-r" in c and str(REPO_DIR / "requirements-runtime.txt") in c for c in calls))
        n = len(calls)
        self.assertIn("runtime-venv", self._sync(install_packages=True)["unchanged"])
        self.assertEqual(len(calls), n)

    def test_runtime_venv_is_skipped_without_network_permission_and_in_check_mode(self):
        res = self._sync(install_packages=False)
        self.assertTrue(any(s.startswith("runtime-venv") for s in res["skipped"]))
        res = self._sync(apply=False, install_packages=True)
        self.assertIn("runtime-venv", res["changed"])
        self.assertFalse((self.pi / "venv").exists())

    def test_runtime_venv_failure_is_a_warning_not_a_crash(self):
        import host_sync.runtime as rt
        orig = rt.subprocess.run
        rt.subprocess.run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "boom")
        self.addCleanup(setattr, rt.subprocess, "run", orig)
        res = self._sync(install_packages=True)
        self.assertNotIn("runtime-venv", res["changed"])
        self.assertTrue(any("runtime-venv" in w and "boom" in w for w in res["warnings"]))

    def test_runtime_venv_is_rebuilt_clean_when_requirements_change_or_python_is_gone(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(list(cmd))
            if "venv" in cmd:
                py = pathlib.Path(cmd[-1]) / "bin" / "python"
                py.parent.mkdir(parents=True, exist_ok=True)
                py.write_text("")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        import host_sync.runtime as rt
        orig = rt.subprocess.run
        rt.subprocess.run = fake_run
        self.addCleanup(setattr, rt.subprocess, "run", orig)

        self._sync(install_packages=True)
        stamp = self.pi / "venv" / ".requirements.sha256"
        stamp.write_text("stale\n")
        calls.clear()
        res = self._sync(install_packages=True)
        self.assertIn("runtime-venv", res["changed"])
        self.assertTrue(any("venv" in c and "--clear" in c for c in calls))
        self.assertNotEqual(stamp.read_text().strip(), "stale")

        (self.pi / "venv" / "bin" / "python").unlink()
        (self.pi / "venv" / "bin" / "python").symlink_to(self.pi / "gone")
        calls.clear()
        self.assertIn("runtime-venv", self._sync(install_packages=True)["changed"])
        self.assertTrue(any("--clear" in c for c in calls))

    def test_skip_env_var_wins_in_check_mode_too_and_only_for_the_value_1(self):
        os.environ["H2_WORKFLOW_SKIP_RUNTIME_VENV"] = "1"
        res = self._sync(apply=False, install_packages=True)
        self.assertNotIn("runtime-venv", res["changed"])
        self.assertTrue(any(s.startswith("runtime-venv") for s in res["skipped"]))
        os.environ["H2_WORKFLOW_SKIP_RUNTIME_VENV"] = "0"
        self.assertIn("runtime-venv", self._sync(apply=False, install_packages=True)["changed"])

    def test_legacy_copy_failure_is_a_warning_and_not_reported_as_changed(self):
        self.legacy.mkdir()
        (self.legacy / "config.sh").write_text("X=1\n")
        import host_sync.runtime as rt
        orig = rt._copy_private
        def boom(*a, **k):
            raise PermissionError("nope")
        rt._copy_private = boom
        self.addCleanup(setattr, rt, "_copy_private", orig)
        res = self._sync()
        self.assertNotIn("legacy-runtime", res["changed"])
        self.assertTrue(any("legacy-runtime" in w and "nope" in w for w in res["warnings"]))

    def test_copied_secrets_are_0600_whatever_the_source_mode(self):
        self.legacy.mkdir()
        for n in ("credentials.json", "config.sh"):
            (self.legacy / n).write_text("{}")
            (self.legacy / n).chmod(0o644)
        self._sync()
        for n in ("credentials.json", "config.sh"):
            self.assertEqual((self.pi / n).stat().st_mode & 0o777, 0o600)

    def test_credentials_saved_before_the_first_sync_are_merged_not_orphaned(self):
        self.legacy.mkdir()
        (self.legacy / "credentials.json").write_text(json.dumps({"p:old": "1", "p:both": "legacy"}))
        (self.pi / "credentials.json").write_text(json.dumps({"p:new": "2", "p:both": "kept"}))
        (self.pi / "credentials.json").chmod(0o600)
        res = self._sync()
        self.assertIn("legacy-runtime", res["changed"])
        merged = json.loads((self.pi / "credentials.json").read_text())
        self.assertEqual(merged, {"p:new": "2", "p:both": "kept", "p:old": "1"})
        self.assertEqual((self.pi / "credentials.json").stat().st_mode & 0o777, 0o600)
        self.assertIn("legacy-runtime", self._sync()["unchanged"])

    def _fake_pip(self, fail=False):
        import host_sync.runtime as rt

        def fake_run(cmd, **kw):
            if "venv" in cmd:
                py = pathlib.Path(cmd[-1]) / "bin" / "python"
                py.parent.mkdir(parents=True, exist_ok=True)
                py.write_text("")
            elif fail:
                return subprocess.CompletedProcess(cmd, 1, "", "offline")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        orig = rt.subprocess.run
        rt.subprocess.run = fake_run
        self.addCleanup(setattr, rt.subprocess, "run", orig)

    def test_failed_rebuild_keeps_the_working_venv_and_leaves_no_staging_dir(self):
        self._fake_pip()
        self._sync(install_packages=True)
        venv = self.pi / "venv"
        (venv / "marker").write_text("keep")
        (venv / ".requirements.sha256").write_text("stale\n")
        self._fake_pip(fail=True)
        res = self._sync(install_packages=True)
        self.assertNotIn("runtime-venv", res["changed"])
        self.assertEqual((venv / "marker").read_text(), "keep")
        self.assertEqual([p.name for p in self.pi.iterdir() if p.name.startswith("venv.")], [])

    def test_first_failed_build_leaves_no_half_built_venv(self):
        self._fake_pip(fail=True)
        self._sync(install_packages=True)
        self.assertFalse((self.pi / "venv").exists())

    def test_symlinked_venv_is_never_touched(self):
        victim = self.home / "victim"
        victim.mkdir()
        (victim / "important.txt").write_text("x")
        (self.pi / "venv").symlink_to(victim)
        self._fake_pip()
        res = self._sync(install_packages=True)
        self.assertTrue(any("symlink" in w for w in res["warnings"]))
        self.assertTrue((victim / "important.txt").exists())

    def test_corrupt_stamp_is_treated_as_stale_not_a_crash(self):
        self._fake_pip()
        self._sync(install_packages=True)
        (self.pi / "venv" / ".requirements.sha256").write_bytes(b"\xff\xfe\x00")
        res = self._sync(install_packages=False)
        self.assertTrue(any(s.startswith("runtime-venv") for s in res["skipped"]))

    def test_check_and_apply_agree_once_everything_is_migrated_or_offline(self):
        self.legacy.mkdir()
        (self.legacy / "credentials.json").write_text(json.dumps({"k": "v"}))
        self._sync()
        res = self._sync(apply=False)
        self.assertIn("legacy-runtime", res["unchanged"])
        res = self._sync(apply=False, install_packages=False)
        self.assertTrue(any(s.startswith("runtime-venv") for s in res["skipped"]))

    def test_merge_ignores_a_preexisting_world_readable_tmp_file(self):
        self.legacy.mkdir()
        (self.legacy / "credentials.json").write_text(json.dumps({"a": "1"}))
        (self.pi / "credentials.json").write_text(json.dumps({"b": "2"}))
        (self.pi / "credentials.json").chmod(0o600)
        (self.pi / "credentials.json.tmp").write_text("x")
        (self.pi / "credentials.json.tmp").chmod(0o644)
        self._sync()
        self.assertEqual((self.pi / "credentials.json").stat().st_mode & 0o777, 0o600)

    def test_unreadable_legacy_file_does_not_leave_an_empty_copy_that_blocks_retry(self):
        self.legacy.mkdir()
        (self.legacy / "config.sh").write_text("X=1\n")
        (self.legacy / "config.sh").chmod(0)
        self.addCleanup((self.legacy / "config.sh").chmod, 0o600)
        if os.access(self.legacy / "config.sh", os.R_OK):
            self.skipTest("running as a user that ignores file modes")
        self._sync()
        self.assertFalse((self.pi / "config.sh").exists())
        (self.legacy / "config.sh").chmod(0o600)
        self._sync()
        self.assertEqual((self.pi / "config.sh").read_text(), "X=1\n")

    def test_failed_swap_restores_the_previous_venv(self):
        self._fake_pip()
        self._sync(install_packages=True)
        venv = self.pi / "venv"
        (venv / "marker").write_text("keep")
        (venv / ".requirements.sha256").write_text("stale\n")
        import host_sync.runtime as rt
        real = rt.os.replace
        def flaky(src, dst):
            if "venv.new-" in str(src):
                raise OSError("swap failed")
            return real(src, dst)
        rt.os.replace = flaky
        self.addCleanup(setattr, rt.os, "replace", real)
        res = self._sync(install_packages=True)
        self.assertTrue(any("swap failed" in w for w in res["warnings"]))
        self.assertEqual((venv / "marker").read_text(), "keep")

    def test_agent_cred_is_linked_into_the_pi_agent_bin_dir_and_repointed_when_stale(self):
        res = self._sync()
        link = self.pi / "bin" / "agent-cred"
        self.assertIn("agent-cred", res["changed"])
        self.assertEqual(link.resolve(), (REPO_DIR / "scripts" / "credentials" / "agent-cred").resolve())
        self.assertIn("agent-cred", self._sync()["unchanged"])
        link.unlink()
        link.symlink_to(self.home / "elsewhere")
        self.assertIn("agent-cred", self._sync()["changed"])
        self.assertEqual(link.resolve(), (REPO_DIR / "scripts" / "credentials" / "agent-cred").resolve())

    def test_agent_cred_never_replaces_a_regular_file(self):
        (self.pi / "bin").mkdir()
        (self.pi / "bin" / "agent-cred").write_text("mine")
        res = self._sync()
        self.assertEqual((self.pi / "bin" / "agent-cred").read_text(), "mine")
        self.assertTrue(any("agent-cred" in w for w in res["warnings"]))

    def test_outside_agent_is_linked_repointed_preserved_and_uninstalled(self):
        res = self._sync()
        link = self.pi / "bin" / "outside-agent"
        expected = (REPO_DIR / "scripts" / "outside-agent.sh").resolve()
        self.assertIn("outside-agent", res["changed"])
        self.assertEqual(link.resolve(), expected)
        self.assertIn("outside-agent", self._sync()["unchanged"])

        link.unlink()
        link.symlink_to(self.home / "elsewhere")
        self.assertIn("outside-agent", self._sync()["changed"])
        self.assertEqual(link.resolve(), expected)

        un = self.mod.uninstall_host(REPO_DIR, home_dir=self.home, pi_agent_dir=self.pi, apply=True)
        self.assertIn("outside-agent", un["changed"])
        self.assertFalse(link.exists() or link.is_symlink())

        (self.pi / "bin").mkdir(exist_ok=True)
        link.write_text("mine")
        res2 = self._sync()
        self.assertEqual(link.read_text(), "mine")
        self.assertTrue(any("outside-agent" in w for w in res2["warnings"]))

    def test_kiro_gateway_state_is_migrated_with_the_other_runtime_files(self):
        self.legacy.mkdir()
        (self.legacy / "kiro-gateway.state").write_text("current=abc\n")
        self._sync()
        self.assertEqual((self.pi / "kiro-gateway.state").read_text(), "current=abc\n")

    def test_legacy_credentials_are_not_merged_back_after_the_first_migration(self):
        self.legacy.mkdir()
        (self.legacy / "credentials.json").write_text(json.dumps({"agent-skills-setup:a:u": "1"}))
        self._sync()
        (self.pi / "credentials.json").write_text(json.dumps({}))
        res = self._sync()
        self.assertEqual(json.loads((self.pi / "credentials.json").read_text()), {})
        self.assertIn("legacy-runtime", res["unchanged"])

    def test_an_unreadable_credentials_file_does_not_close_the_migration(self):
        self.legacy.mkdir()
        (self.legacy / "credentials.json").write_text(json.dumps({"agent-skills-setup:a:u": "1"}))
        (self.pi / "credentials.json").write_text("{not json")
        res = self._sync()
        self.assertFalse((self.pi / ".legacy-runtime-migrated").exists())
        self.assertTrue(any("cannot compare" in w for w in res["warnings"]))
        (self.pi / "credentials.json").write_text(json.dumps({}))
        self._sync()
        self.assertEqual(json.loads((self.pi / "credentials.json").read_text()), {"agent-skills-setup:a:u": "1"})

    def test_estimate_cost_usd_effort_suffix_strip_is_linear(self):
        import time

        from host_sync.catalog import _strip_effort_suffixes, estimate_cost_usd

        self.assertEqual(_strip_effort_suffixes("gemini-4-neon-h-preview"), "gemini-4-neon")
        for adversarial in ("-h" * 5000, "gemini" + "-l" * 5000, "-h" * 5000 + "x"):
            t0 = time.perf_counter()
            estimate_cost_usd(adversarial, 1000, 1000)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertLess(elapsed_ms, 500.0, f"estimate_cost_usd took {elapsed_ms:.1f} ms on adversarial suffixes")

    def test_sync_state_records_converged_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            agent = home / ".pi" / "agent"
            home.mkdir()
            agent.mkdir(parents=True)
            (home / ".zshrc").write_text("", encoding="utf-8")
            with unittest.mock.patch.dict(os.environ, {"H2_WORKFLOW_SKIP_RUNTIME_VENV": "1"}):
                res_warn = self.mod.sync_host(
                    repo_dir=REPO_DIR,
                    home_dir=home,
                    pi_agent_dir=agent,
                    shell_rc=home / ".zshrc",
                    apply=True,
                    install_packages=False,
                )
                state_warn = json.loads((agent / self.mod.STATE_FILENAME).read_text(encoding="utf-8"))
                self.assertTrue(res_warn["missingPackages"])
                self.assertIs(state_warn["converged"], False)

                res_clean = self.mod.sync_host(
                    repo_dir=REPO_DIR,
                    home_dir=home,
                    pi_agent_dir=agent,
                    shell_rc=home / ".zshrc",
                    apply=True,
                    skip_packages=True,
                )
                state_clean = json.loads((agent / self.mod.STATE_FILENAME).read_text(encoding="utf-8"))
                self.assertEqual(res_clean["warnings"], [])
                self.assertEqual(res_clean["missingPackages"], [])
                self.assertIs(state_clean["converged"], True)

    def test_converged_is_false_when_external_skills_or_venv_need_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            agent = home / ".pi" / "agent"
            home.mkdir()
            agent.mkdir(parents=True)
            (home / ".zshrc").write_text("", encoding="utf-8")

            # Missing external skills under --no-install-packages must keep converged=False
            with unittest.mock.patch.dict(os.environ, {"H2_WORKFLOW_SKIP_RUNTIME_VENV": "1"}):
                self.mod.sync_host(
                    repo_dir=REPO_DIR,
                    home_dir=home,
                    pi_agent_dir=agent,
                    shell_rc=home / ".zshrc",
                    apply=True,
                    skip_packages=True,
                    install_packages=False,
                    profiles=["private"],
                )
                state_ext = json.loads((agent / self.mod.STATE_FILENAME).read_text(encoding="utf-8"))
                self.assertTrue(state_ext.get("missingExternalSkills"))
                self.assertIs(state_ext["converged"], False)

            # Missing runtime venv under --no-install-packages (when skip env is not set) must keep converged=False
            env_without_skip = {k: v for k, v in os.environ.items() if k != "H2_WORKFLOW_SKIP_RUNTIME_VENV"}
            with unittest.mock.patch.dict(os.environ, env_without_skip, clear=True):
                self.mod.sync_host(
                    repo_dir=REPO_DIR,
                    home_dir=home,
                    pi_agent_dir=agent,
                    shell_rc=home / ".zshrc",
                    apply=True,
                    skip_packages=True,
                    install_packages=False,
                    profiles=[],
                )
                state_venv = json.loads((agent / self.mod.STATE_FILENAME).read_text(encoding="utf-8"))
                self.assertIs(state_venv["converged"], False)

                # Once venv builds cleanly, post-lock state flips to converged=True
                self._fake_pip()
                self.mod.sync_host(
                    repo_dir=REPO_DIR,
                    home_dir=home,
                    pi_agent_dir=agent,
                    shell_rc=home / ".zshrc",
                    apply=True,
                    skip_packages=True,
                    install_packages=True,
                    profiles=[],
                )
                state_ready = json.loads((agent / self.mod.STATE_FILENAME).read_text(encoding="utf-8"))
                self.assertIs(state_ready["converged"], True)


if __name__ == "__main__":
    unittest.main()
