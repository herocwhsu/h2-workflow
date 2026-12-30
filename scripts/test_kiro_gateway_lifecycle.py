#!/usr/bin/env python3
"""Lifecycle tests for scripts/kiro-gateway/kiro-gateway.sh with docker and git stubbed out."""

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import time
import types
import unittest

SCRIPT = pathlib.Path(__file__).with_name("kiro-gateway") / "kiro-gateway.sh"


class TestKiroGatewayLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.home = self.root / "home"
        (self.home / ".pi" / "agent").mkdir(parents=True)
        self.calls = self.root / "docker.calls"
        self.calls.write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def run_bash(self, body: str, extra_env=None):
        env = {
            **os.environ,
            "HOME": str(self.home),
            "PI_CODING_AGENT_DIR": str(self.home / ".pi" / "agent"),
            "KIRO_GATEWAY_STATE_FILE": str(self.home / ".pi" / "agent" / "kiro-gateway.state"),
            "DOCKER_CALLS": str(self.calls),
            "SKIP_HEALTH_PROBE": "1",
            **(extra_env or {}),
        }
        script = textwrap.dedent(
            f"""
            set -euo pipefail
            source "{SCRIPT}"
            docker() {{ echo "$*" >> "$DOCKER_CALLS"; return "${{DOCKER_RC:-0}}"; }}
            require_docker() {{ :; }}
            resolve_build_path() {{ :; }}
            build_path() {{ echo "{self.root}/repo"; }}
            fix_guard() {{ :; }}
            git() {{ :; }}
            container_status() {{ echo "${{FAKE_CONTAINER_STATUS:-running}}"; }}
            image_exists() {{ return 0; }}
            """
        ) + textwrap.dedent(body)
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30)

    def docker_calls(self):
        return self.calls.read_text().splitlines()

    def test_catalog_model_derives_and_fails_without_model(self):
        import json
        fixture = self.root / 'catalog.json'
        fixture.write_text(json.dumps({'subagentTiers': {'strong': ['claude-opus-fixture'], 'fast': ['claude-sonnet-fixture']}, 'outsideAgents': {}}))
        result = self.run_bash('catalog_model kiro-gw:claude normal', {'OUTSIDE_AGENT_MODELS': str(fixture)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'claude-sonnet-fixture')
        result = self.run_bash('catalog_model kiro-gw:gpt normal', {'OUTSIDE_AGENT_MODELS': str(fixture)})
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr)

    def test_uninstall_removes_container_env_state_and_fallback_key_file(self):
        env_file = self.home / ".env.kiro-gateway"
        env_file.write_text("PROXY_API_KEY=x\n")
        key_file = self.home / ".kiro-gateway-proxy-key.sh"
        key_file.write_text("export KIRO_PROXY_KEY=x\n")
        state = self.home / ".pi" / "agent" / "kiro-gateway.state"
        state.write_text("current=abc\n")
        r = self.run_bash("cmd_uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(env_file.exists() or key_file.exists() or state.exists())
        calls = self.docker_calls()
        self.assertTrue(any(c.startswith("stop") for c in calls))
        self.assertTrue(any(c.startswith("rm kiro-gateway") for c in calls))
        self.assertIn("Kept", r.stdout)

    def test_update_recreates_container_when_env_changed_even_if_image_is_current(self):
        env_file = self.home / ".env.kiro-gateway"
        env_file.write_text("LANGFUSE_HOST=old\n")
        r = self.run_bash(
            """
            render_env_file() { echo "LANGFUSE_HOST=new" > "$HOME/.env.kiro-gateway"; }
            build_image() { echo sha1; }
            read_state() { echo sha1; }
            start_container() { echo "start $1" >> "$DOCKER_CALLS"; }
            write_state() { :; }
            cmd_update
            """
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("start sha1", self.docker_calls())
        self.assertNotIn("Already up to date", r.stdout)

    def test_update_is_a_noop_when_image_and_env_are_unchanged(self):
        (self.home / ".env.kiro-gateway").write_text("LANGFUSE_HOST=same\n")
        r = self.run_bash(
            """
            render_env_file() { echo "LANGFUSE_HOST=same" > "$HOME/.env.kiro-gateway"; }
            build_image() { echo sha1; }
            read_state() { echo sha1; }
            start_container() { echo "start $1" >> "$DOCKER_CALLS"; }
            cmd_update
            """
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Already up to date", r.stdout)
        self.assertFalse(any(c.startswith("start") for c in self.docker_calls()))

    def test_failed_update_restores_previous_image_and_keeps_state(self):
        (self.home / ".env.kiro-gateway").write_text("A=1\n")
        state = self.home / ".pi" / "agent" / "kiro-gateway.state"
        state.write_text("current=old\n")
        r = self.run_bash(
            """
            render_env_file() { echo "A=2" > "$HOME/.env.kiro-gateway"; }
            build_image() { echo new; }
            read_state() { echo old; }
            start_container() { echo "start $1" >> "$DOCKER_CALLS"; [[ "$1" == "old" ]]; }
            cmd_update
            """
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("start new", self.docker_calls())
        self.assertIn("start old", self.docker_calls())
        self.assertEqual(state.read_text(), "current=old\n")

    def test_failed_docker_run_is_detected_and_previous_image_and_env_are_restored(self):
        env_file = self.home / ".env.kiro-gateway"
        env_file.write_text("A=old\n")
        r = self.run_bash(
            """
            render_env_file() { echo "A=new" > "$HOME/.env.kiro-gateway"; }
            build_image() { echo new; }
            read_state() { echo old; }
            write_state() { echo "WROTE $1" >> "$DOCKER_CALLS"; }
            kiro_data_dir() { echo "$HOME"; }
            prepare_logs_dir() { :; }
            docker() {
              echo "$*" >> "$DOCKER_CALLS"
              if [[ "$1" == "run" && "$*" == *"kiro-gateway:new"* ]]; then return 125; fi
              return 0
            }
            cmd_update
            """
        )
        self.assertNotEqual(r.returncode, 0)
        calls = self.docker_calls()
        self.assertFalse(any(c.startswith("WROTE") for c in calls), "state must not advance on failure")
        self.assertTrue(any(c.startswith("run") and "kiro-gateway:old" in c for c in calls), "old image restarted")
        self.assertEqual(env_file.read_text(), "A=old\n", "old env restored")

    def test_uninstall_removes_every_kiro_gateway_image_without_xargs(self):
        r = self.run_bash(
            """
            docker() {
              echo "$*" >> "$DOCKER_CALLS"
              if [[ "$1" == "images" ]]; then printf 'kiro-gateway:aaa\\nkiro-gateway:bbb\\nother:1\\n'; fi
              return 0
            }
            cmd_uninstall
            """
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.docker_calls()
        self.assertIn("rmi kiro-gateway:aaa", calls)
        self.assertIn("rmi kiro-gateway:bbb", calls)
        self.assertNotIn("rmi other:1", calls)

    def test_logs_dir_is_private_when_container_can_write(self):
        r = self.run_bash('prepare_logs_dir sha1; stat -f %Lp "$HOME/kiro-gateway-logs" 2>/dev/null || stat -c %a "$HOME/kiro-gateway-logs"')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip().splitlines()[-1], "700")

    def test_logs_dir_is_widened_only_when_container_cannot_write(self):
        r = self.run_bash(
            'prepare_logs_dir sha1; stat -f %Lp "$HOME/kiro-gateway-logs" 2>/dev/null || stat -c %a "$HOME/kiro-gateway-logs"',
            {"DOCKER_RC": "1"},
        )
        self.assertEqual(r.stdout.strip().splitlines()[-1], "777")
        self.assertIn("widened", r.stderr)

    def agent_cred_env(self):
        return {"AGENT_CRED_BACKENDS": "file"}

    def test_store_proxy_key_stores_through_agent_cred_and_emits_the_resolver_snippet(self):
        r = self.run_bash("export KIRO_PROXY_KEY='k\"ey $(touch /tmp/pwned-by-test)'\nstore_proxy_key 2>/dev/null", self.agent_cred_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("agent-cred", r.stdout)
        self.assertIn("get kiro-gateway proxy-key", r.stdout)
        self.assertNotIn("security", r.stdout)
        self.assertNotIn("k\"ey", r.stdout)
        import json
        stored = json.loads((self.home / ".pi" / "agent" / "credentials.json").read_text())
        self.assertEqual(stored, {"common.agents:kiro-gateway:proxy-key": 'k"ey $(touch /tmp/pwned-by-test)'})
        self.assertFalse(pathlib.Path("/tmp/pwned-by-test").exists())

    def test_store_proxy_key_never_overwrites_an_existing_key_with_the_prompt_default(self):
        import json
        cred = self.home / ".pi" / "agent" / "credentials.json"
        cred.write_text(json.dumps({"agent-skills-setup:kiro-gateway:proxy-key": "real"}))
        r = self.run_bash("unset KIRO_PROXY_KEY\nstore_proxy_key >/dev/null 2>&1", self.agent_cred_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(cred.read_text()), {"agent-skills-setup:kiro-gateway:proxy-key": "real"})

    def test_setup_alias_replaces_a_legacy_fenced_block_with_the_neutral_one(self):
        rc = self.home / ".zshrc"
        rc.write_text(
            "export A=1\n# >>> agent-skills-setup kiro-gateway >>>\n"
            "alias claude-kiro='old $(security find-generic-password -s \"agent-skills-setup:kiro-gateway\")'\n"
            "# <<< agent-skills-setup kiro-gateway <<<\nexport B=2\n"
        )
        env = {**self.agent_cred_env(), "SHELL": "/bin/zsh", "KIRO_PROXY_KEY": "k"}
        r = self.run_bash("cmd_setup_alias >/dev/null 2>&1", env)
        self.assertEqual(r.returncode, 0, r.stderr)
        text = rc.read_text()
        self.assertNotIn("agent-skills-setup", text)
        self.assertNotIn("security find-generic-password", text)
        self.assertEqual(text.count("# >>> h2-workflow kiro-gateway >>>"), 1)
        self.assertIn("get kiro-gateway proxy-key", text)
        self.assertIn("export A=1", text)
        self.assertIn("export B=2", text)

    def stub_agent_cred(self):
        log = self.root / "agent-cred.calls"
        stub = self.root / "agent-cred"
        stub.write_text(f"#!/bin/sh\necho \"$*\" >> {log}\ncat >/dev/null 2>&1\nexit 0\n")
        stub.chmod(0o755)
        return stub, log

    def test_uninstall_prints_the_delete_hint_instead_of_running_it(self):
        stub, log = self.stub_agent_cred()
        r = self.run_bash("cmd_uninstall", {"AGENT_CRED": str(stub)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("agent-cred delete kiro-gateway proxy-key", r.stdout)
        self.assertFalse(log.exists(), "uninstall must never call agent-cred")

    def test_other_aliases_in_a_legacy_block_are_moved_to_the_resolver_when_the_block_is_rewritten(self):
        rc = self.home / ".zshrc"
        rc.write_text(
            "# >>> agent-skills-setup kiro-gateway >>>\n"
            "alias codex-kiro='KIRO_PROXY_KEY=$(security find-generic-password -s \"agent-skills-setup:kiro-gateway\" -a \"proxy-key\" -w 2>/dev/null) codex'\n"
            "# <<< agent-skills-setup kiro-gateway <<<\n"
        )
        env = {**self.agent_cred_env(), "SHELL": "/bin/zsh", "KIRO_PROXY_KEY": "k"}
        r = self.run_bash("cmd_setup_alias >/dev/null 2>&1", env)
        self.assertEqual(r.returncode, 0, r.stderr)
        text = rc.read_text()
        self.assertIn("alias codex-kiro=", text)
        self.assertNotIn("find-generic-password", text)
        self.assertIn("get kiro-gateway proxy-key", text.split("alias codex-kiro=")[1])

    def test_store_proxy_key_links_agent_cred_into_the_agent_bin_dir(self):
        env = {**self.agent_cred_env(), "KIRO_PROXY_KEY": "k"}
        r = self.run_bash("store_proxy_key >/dev/null 2>&1", env)
        self.assertEqual(r.returncode, 0, r.stderr)
        link = self.home / ".pi" / "agent" / "bin" / "agent-cred"
        self.assertTrue(link.is_symlink() and link.exists())

    def test_headless_alias_lines_and_the_stale_env_key_file_are_moved_to_the_resolver(self):
        rc = self.home / ".zshrc"
        rc.write_text(
            "# >>> agent-skills-setup kiro-gateway >>>\n"
            "alias codex-kiro='KIRO_PROXY_KEY=${KIRO_PROXY_KEY} codex'\n"
            "# <<< agent-skills-setup kiro-gateway <<<\n"
        )
        key_file = self.home / ".kiro-gateway-proxy-key.sh"
        key_file.write_text("export KIRO_PROXY_KEY=old\n")
        env = {**self.agent_cred_env(), "SHELL": "/bin/zsh", "KIRO_PROXY_KEY": "new"}
        r = self.run_bash("cmd_setup_alias >/dev/null 2>&1", env)
        self.assertEqual(r.returncode, 0, r.stderr)
        text = rc.read_text()
        self.assertNotIn("KIRO_PROXY_KEY=${KIRO_PROXY_KEY}", text)
        self.assertIn("get kiro-gateway proxy-key", text.split("alias codex-kiro=")[1])
        self.assertFalse(key_file.exists())

    def test_health_probe_sends_health_probe_client_header_and_default_skip_clients(self):
        curl_log = self.root / "curl.calls"
        r = self.run_bash(
            f"""
            read_proxy_key() {{ echo testkey; }}
            curl() {{ echo "$*" >> "{curl_log}"; echo "200"; }}
            health_probe
            """
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        curl_args = curl_log.read_text()
        self.assertIn("x-kiro-client: health-probe", curl_args)

        lf_env = self.home / ".pi" / "agent" / "langfuse.env"
        lf_env.write_text(
            "LANGFUSE_HOST=http://localhost:3000\n"
            "LANGFUSE_PUBLIC_KEY=pk-lf-test\n"
            "LANGFUSE_SECRET_KEY=sk-lf-test\n"
        )
        r2 = self.run_bash(
            """
            read_proxy_key() { echo testkey; }
            sync_hermes_env_key() { :; }
            render_env_file
            """,
            {"LANGFUSE_ENV_FILE": str(lf_env)},
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        env_text = (self.home / ".env.kiro-gateway").read_text()
        self.assertIn("LANGFUSE_SKIP_CLIENTS=pi,claude-cli,codex,health-probe", env_text)

    def _prepare_fake_repo(
        self,
        *,
        with_telemetry_marker: bool,
        with_pricing_marker: bool | None = None,
        partial_telemetry: bool = False,
    ) -> pathlib.Path:
        if with_pricing_marker is None:
            with_pricing_marker = with_telemetry_marker
        repo = self.root / "repo"
        kiro = repo / "kiro"
        kiro.mkdir(parents=True, exist_ok=True)
        (kiro / "models_anthropic.py").write_text('    role: Literal["user", "assistant", "system", "developer"]\n')
        (kiro / "responses_adapter.py").write_text(
            "def _flatten_tool_namespaces(declarations):\n"
            "    assistant_tool_calls: Dict[int, dict] = {}\n"
        )
        pricing_text = (
            "def _strip_effort_suffixes(model_base: str) -> str:\n    return model_base\n"
            if with_pricing_marker
            else "def estimate_cost_usd(model, inp, out):\n    return 0.0\n"
        )
        (kiro / "pricing.py").write_text(pricing_text)
        if with_telemetry_marker and not partial_telemetry:
            telemetry_text = (
                "def canonicalize_model_name(model: str) -> str:\n    return model\n"
                "def _langfuse_response_ok(resp, use_otel):\n    return True\n"
                "def _redact_error_window(text, limit):\n    return text\n"
                "def _redact_error_name_values(text, head, value):\n    return text\n"
            )
        elif partial_telemetry:
            telemetry_text = "def canonicalize_model_name(model: str) -> str:\n    return model\n"
        else:
            telemetry_text = "def build_langfuse_batch(event):\n    return []\n"
        (kiro / "telemetry.py").write_text(telemetry_text)
        return repo

    def _run_real_fix_guard(self, body: str, extra_env=None):
        env = {
            **os.environ,
            "HOME": str(self.home),
            "PI_CODING_AGENT_DIR": str(self.home / ".pi" / "agent"),
            "CANONICAL_DIR": str(self.root / "repo"),
            **(extra_env or {}),
        }
        script = textwrap.dedent(
            f"""
            set -euo pipefail
            source "{SCRIPT}"
            """
        ) + textwrap.dedent(body)
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30)

    def test_fix_guard_detects_telemetry_marker_without_applying_patch(self):
        self._prepare_fake_repo(with_telemetry_marker=True)
        git_log = self.root / "git.calls"
        r = self._run_real_fix_guard(
            f"""
            git() {{ echo "$*" >> "{git_log}"; return 1; }}
            fix_guard
            """
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Fix-guard: telemetry normalization and OTLP fields present.", r.stdout)
        self.assertIn("Fix-guard: pricing suffix stripping and helium rule present.", r.stdout)
        self.assertFalse(git_log.exists(), "git must not be called when all markers are present")

    def test_fix_guard_applies_split_pricing_and_telemetry_patches(self):
        repo = self._prepare_fake_repo(with_telemetry_marker=False, with_pricing_marker=False)
        git_log = self.root / "git.calls"
        pricing_patch = SCRIPT.parent / "patches" / "kiro-gateway-pricing.patch"
        telemetry_patch = SCRIPT.parent / "patches" / "kiro-gateway-telemetry.patch"
        self.assertTrue(pricing_patch.is_file(), f"missing tracked patch: {pricing_patch}")
        self.assertTrue(telemetry_patch.is_file(), f"missing tracked patch: {telemetry_patch}")
        r = self._run_real_fix_guard(
            f"""
            git() {{
              echo "$*" >> "{git_log}"
              if [[ "$*" == *" apply --check "* ]]; then
                return 0
              fi
              if [[ "$*" == *"{pricing_patch}"* ]]; then
                printf 'def _strip_effort_suffixes(model_base: str) -> str:\\n    return model_base\\n' >> "{repo}/kiro/pricing.py"
                return 0
              fi
              if [[ "$*" == *"{telemetry_patch}"* ]]; then
                printf 'def canonicalize_model_name(model: str) -> str:\\n    return model\\n' >> "{repo}/kiro/telemetry.py"
                printf 'def _langfuse_response_ok(resp, use_otel):\\n    return True\\n' >> "{repo}/kiro/telemetry.py"
                printf 'def _redact_error_window(text, limit):\\n    return text\\n' >> "{repo}/kiro/telemetry.py"
                printf 'def _redact_error_name_values(text, head, value):\\n    return text\\n' >> "{repo}/kiro/telemetry.py"
                return 0
              fi
              return 1
            }}
            fix_guard
            """
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Fix-guard: pricing suffix stripping and helium rule patch applied.", r.stdout)
        self.assertIn("Fix-guard: telemetry normalization and OTLP fields patch applied.", r.stdout)
        calls = git_log.read_text().splitlines()
        self.assertEqual(len(calls), 4)
        self.assertIn(f"apply --check {pricing_patch}", calls[0])
        self.assertIn(f"apply {pricing_patch}", calls[1])
        self.assertIn(f"apply --check {telemetry_patch}", calls[2])
        self.assertIn(f"apply {telemetry_patch}", calls[3])

    def test_fix_guard_detects_partial_telemetry_markers(self):
        repo = self._prepare_fake_repo(with_telemetry_marker=True, with_pricing_marker=True, partial_telemetry=True)
        git_log = self.root / "git.calls"
        telemetry_patch = SCRIPT.parent / "patches" / "kiro-gateway-telemetry.patch"
        r = self._run_real_fix_guard(
            f"""
            git() {{
              echo "$*" >> "{git_log}"
              if [[ "$*" == *" apply --check "* ]]; then
                return 0
              fi
              if [[ "$*" == *"{telemetry_patch}"* ]]; then
                printf 'def _langfuse_response_ok(resp, use_otel):\\n    return True\\n' >> "{repo}/kiro/telemetry.py"
                printf 'def _redact_error_window(text, limit):\\n    return text\\n' >> "{repo}/kiro/telemetry.py"
                printf 'def _redact_error_name_values(text, head, value):\\n    return text\\n' >> "{repo}/kiro/telemetry.py"
                return 0
              fi
              return 1
            }}
            fix_guard
            """
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Fix-guard: pricing suffix stripping and helium rule present.", r.stdout)
        self.assertIn("Fix-guard: telemetry normalization and OTLP fields patch applied.", r.stdout)

    def test_render_env_file_respects_langfuse_skip_clients_and_catalog_path(self):
        lf_env = self.home / ".pi" / "agent" / "langfuse.env"
        lf_env.write_text(
            "LANGFUSE_HOST=http://localhost:3000\n"
            "LANGFUSE_PUBLIC_KEY=pk-lf-test\n"
            "LANGFUSE_SECRET_KEY=sk-lf-test\n"
            'LANGFUSE_SKIP_CLIENTS="pi,custom-cli"\n'
        )
        r = self.run_bash(
            """
            read_proxy_key() { echo testkey; }
            sync_hermes_env_key() { :; }
            render_env_file
            """,
            {"LANGFUSE_ENV_FILE": str(lf_env)},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        env_text = (self.home / ".env.kiro-gateway").read_text()
        self.assertIn("PRICING_CATALOG_FILE=/app/catalog.json", env_text)
        self.assertIn("LANGFUSE_SKIP_CLIENTS=pi,custom-cli", env_text)

        # Explicit empty caller env must be preserved, not overwritten by default.
        r_empty = self.run_bash(
            """
            read_proxy_key() { echo testkey; }
            sync_hermes_env_key() { :; }
            render_env_file
            """,
            {"LANGFUSE_ENV_FILE": str(lf_env), "LANGFUSE_SKIP_CLIENTS": ""},
        )
        self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
        env_empty = (self.home / ".env.kiro-gateway").read_text()
        self.assertIn("LANGFUSE_SKIP_CLIENTS=\n", env_empty)

        # Newline injection in LANGFUSE_SKIP_CLIENTS must abort loudly without corrupting existing env file.
        prior_env = (self.home / ".env.kiro-gateway").read_text()
        self.assertIn("LANGFUSE_HOST=", prior_env)
        r_nl = self.run_bash(
            """
            read_proxy_key() { echo testkey; }
            sync_hermes_env_key() { :; }
            render_env_file
            """,
            {"LANGFUSE_ENV_FILE": str(lf_env), "LANGFUSE_SKIP_CLIENTS": "pi\nFAKE_REASONING=true"},
        )
        self.assertNotEqual(r_nl.returncode, 0)
        self.assertIn("newlines", r_nl.stderr)
        self.assertEqual(
            (self.home / ".env.kiro-gateway").read_text(),
            prior_env,
            "failed render_env_file must not truncate or corrupt existing .env.kiro-gateway",
        )

    def test_fix_guard_fails_when_telemetry_patch_missing_or_marker_still_absent(self):
        self._prepare_fake_repo(with_telemetry_marker=False, with_pricing_marker=True)
        # Missing patch file
        r_missing = self._run_real_fix_guard(
            f"""
            PATCH_FILE_TELEMETRY="{self.root}/does-not-exist.patch"
            git() {{ return 0; }}
            fix_guard
            """
        )
        self.assertNotEqual(r_missing.returncode, 0)
        self.assertIn("Fix patch missing", r_missing.stderr)

        # Patch check fails
        r_check = self._run_real_fix_guard(
            """
            git() { return 1; }
            fix_guard
            """
        )
        self.assertNotEqual(r_check.returncode, 0)
        self.assertIn("will not apply cleanly", r_check.stderr)

        # Patch applies but marker is still absent
        r_absent = self._run_real_fix_guard(
            """
            git() { return 0; }
            fix_guard
            """
        )
        self.assertNotEqual(r_absent.returncode, 0)
        self.assertIn("still absent after patch", r_absent.stderr)

    def test_tracked_pricing_and_telemetry_patches_apply_and_execute_correctly(self):
        """Apply both tracked patches via real git apply against pinned pre-patch fixtures and run the patched code."""
        repo = self.root / "upstream-fixture"
        kiro_dir = repo / "kiro"
        kiro_dir.mkdir(parents=True)
        (kiro_dir / "__init__.py").write_text("")

        # Pinned pre-patch kiro/pricing.py matching upstream hunks
        (kiro_dir / "pricing.py").write_text(
            textwrap.dedent(
                """\
                # pinned upstream pre-patch fixture (lines 1-13)
                # 2
                # 3
                # 4
                # 5
                # 6
                # 7
                # 8
                # 9
                # 10
                # 11
                import json
                import os
                import pathlib
                import re
                from typing import Any, Optional

                _EFFORT_SUFFIX_RE = re.compile(r"(?:-(?:l|m|h|xh|low|medium|high|xhigh)|:(?:low|medium|high|xhigh))$")

                DEFAULT_PRICING_RULES: tuple[dict[str, Any], ...] = (
                    {"match": "opus-5.5|opus-5-5", "matchType": "substring", "input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0},
                    {"match": "opus-5|opus-4-6|opus-4.6", "matchType": "substring", "input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0},
                    {"match": "sonnet", "matchType": "substring", "input": 3.0, "output": 15.0, "cacheRead": 0.3, "cacheWrite": 3.75},
                    {"match": "haiku", "matchType": "substring", "input": 0.8, "output": 4.0, "cacheRead": 0.08, "cacheWrite": 1.0},
                    {"match": "gpt-5|gpt-6", "matchType": "substring", "input": 2.0, "output": 10.0, "cacheRead": 0.2, "cacheWrite": 0.0},
                    {"match": "^gemini-4-hydrogen$", "matchType": "baseRegex", "input": 1.5, "output": 7.5, "cacheRead": 0.075, "cacheWrite": 0.0},
                    {"match": "^gemini-4-(?:argon|carbon|neon)$|^gemini-pro-orchestrator(?:$|[-@])", "matchType": "baseRegex", "input": 2.0, "output": 10.0, "cacheRead": 0.1, "cacheWrite": 0.0},
                    {"match": "^gemini-3\\\\.(?:8|7|6)-flash$", "matchType": "baseRegex", "input": 0.75, "output": 3.75, "cacheRead": 0.075, "cacheWrite": 0.75},
                    {"match": "^gemini-3\\\\.5-flash$", "matchType": "baseRegex", "input": 1.5, "output": 9.0, "cacheRead": 0.15, "cacheWrite": 1.5},
                    {"match": "^gemini-3\\\\.1-pro", "matchType": "baseRegex", "input": 2.0, "output": 12.0, "cacheRead": 0.2, "cacheWrite": 2.0},
                )


                def load_pricing_rules(catalog_file: Optional[str] = None) -> tuple[dict[str, Any], ...]:
                    p = catalog_file or os.getenv("PRICING_CATALOG_FILE")
                    if p and pathlib.Path(p).is_file():
                        data = json.loads(pathlib.Path(p).read_text(encoding="utf-8"))
                        if isinstance(data.get("pricing"), list):
                            return tuple(data["pricing"])
                    return DEFAULT_PRICING_RULES
                """
            )
            + "\n" * 44
            + textwrap.dedent(
                """\
                def estimate_cost_usd(
                    model: str,
                    input_tokens: int,
                    output_tokens: int,
                    cache_read: int = 0,
                    cache_write: int = 0,
                    catalog_file: Optional[str] = None,
                ) -> float:
                    if not (input_tokens or output_tokens or cache_read or cache_write):
                        return 0.0

                    m = (model or "").lower()
                    base = _EFFORT_SUFFIX_RE.sub("", m.rsplit("/", 1)[-1])

                    for rule in load_pricing_rules(catalog_file):
                        pattern = str(rule.get("match") or "")
                        mtype = rule.get("matchType", "substring")
                        hit = bool(re.search(pattern, base)) if mtype == "baseRegex" else any(p in m for p in pattern.split("|"))
                        if hit:
                            return round(
                                (input_tokens * float(rule.get("input", 0.0))
                                 + output_tokens * float(rule.get("output", 0.0))
                                 + cache_read * float(rule.get("cacheRead", 0.0))
                                 + cache_write * float(rule.get("cacheWrite", 0.0))) / 1_000_000.0,
                                8,
                            )
                    return 0.0
                """
            )
        )

        # Pinned pre-patch kiro/telemetry.py matching upstream hunks
        (kiro_dir / "telemetry.py").write_text(
            textwrap.dedent(
                """\
                \"\"\"Telemetry fixture matching upstream kiro/telemetry.py lines.
                2
                3
                4
                5
                6
                7
                8
                duration, stop reason, errors, client) to:
                \"\"\"
                import asyncio
                import base64
                import json
                import os
                import threading
                import uuid
                from dataclasses import asdict, dataclass, field
                from datetime import datetime, timedelta, timezone
                from pathlib import Path
                from typing import Any, Dict, Mapping, Optional, Set

                import httpx
                from loguru import logger

                from kiro.pricing import estimate_cost_usd

                _FILE_LOCK = threading.Lock()
                _PENDING_TASKS: Set[asyncio.Task] = set()
                _WRITE_WARNED: Set[str] = set()


                def _utc_now_iso() -> str:
                    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


                @dataclass
                class UsageEvent:
                    endpoint: str = "messages"
                    model: str = "claude-sonnet-5-5"
                    client: str = "other"
                    input_tokens: int = 0
                    output_tokens: int = 0
                    total_tokens: int = 0
                    duration_ms: float = 0.0
                    ttft_ms: Optional[float] = None
                    status_code: int = 200
                    stop_reason: Optional[str] = "end_turn"
                    truncated: bool = False
                    tool_calls_count: int = 0
                    account_id: Optional[str] = None
                    error: Optional[str] = None
                    timestamp: str = field(default_factory=lambda: _utc_now_iso())


                def _iso_from_dt(dt: datetime) -> str:
                    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


                def build_langfuse_batch(event: UsageEvent) -> list[Dict[str, Any]]:
                    trace_id = str(uuid.uuid4())
                    gen_id = str(uuid.uuid4())
                    end_dt = datetime.now(timezone.utc)
                    start_dt = end_dt - timedelta(milliseconds=max(0.0, float(event.duration_ms or 0.0)))
                    start_ts = _iso_from_dt(start_dt)
                    end_ts = _iso_from_dt(end_dt)
                    completion_start_ts = None
                    if event.ttft_ms is not None:
                        ttft_clamped = min(float(event.ttft_ms), max(0.0, float(event.duration_ms or 0.0)))
                        completion_start_ts = _iso_from_dt(start_dt + timedelta(milliseconds=ttft_clamped))

                    model_name = f"kiro/{event.model}" if event.model and not event.model.startswith("kiro/") else (event.model or "kiro/unknown")
                    level = "ERROR" if event.status_code >= 400 or event.error else "DEFAULT"

                    tags = [
                        "kiro-gateway",
                        f"harness:{event.client}",
                        f"client:{event.client}",
                        f"endpoint:{event.endpoint}",
                        f"model:{event.model}",
                    ]
                    if event.truncated:
                        tags.append("truncated")

                    total_tokens = event.total_tokens or (event.input_tokens + event.output_tokens)
                    cost_usd = estimate_cost_usd(event.model, event.input_tokens, event.output_tokens)
                    metadata: Dict[str, Any] = {
                        "source": "kiro-gateway",
                        "endpoint": event.endpoint,
                        "client": event.client,
                        "status_code": event.status_code,
                    }
                    if event.account_id:
                        metadata["account_id"] = event.account_id
                    if event.error:
                        metadata["error"] = event.error

                    usage_body: Dict[str, Any] = {
                        "input": event.input_tokens,
                        "output": event.output_tokens,
                        "total": total_tokens,
                    }
                    gen_body: Dict[str, Any] = {
                        "id": gen_id,
                        "traceId": trace_id,
                        "name": f"kiro:{event.endpoint}",
                        "model": model_name,
                        "startTime": start_ts,
                        "endTime": end_ts,
                        "level": level,
                        "usage": usage_body,
                        "metadata": metadata,
                    }
                    if completion_start_ts is not None:
                        gen_body["completionStartTime"] = completion_start_ts
                    if event.error:
                        gen_body["statusMessage"] = event.error[:500]

                    trace_body: Dict[str, Any] = {
                        "id": trace_id,
                        "timestamp": start_ts,
                        "name": f"kiro-gateway:{event.client}",
                        "tags": tags,
                        "metadata": metadata,
                    }

                    return [
                        {"id": str(uuid.uuid4()), "type": "trace-create", "timestamp": start_ts, "body": trace_body},
                        {"id": str(uuid.uuid4()), "type": "generation-create", "timestamp": end_ts, "body": gen_body},
                    ]


                def build_langfuse_otlp(event: UsageEvent) -> Dict[str, Any]:
                    \"\"\"Build an OTLP/HTTP JSON payload for Langfuse v4 /api/public/otel/v1/traces.\"\"\"
                    trace_id = uuid.uuid4().hex
                    span_id = uuid.uuid4().hex[:16]
                    end_ns = int(datetime.now(timezone.utc).timestamp() * 1_000_000_000)
                    dur_ns = int(max(0.0, event.duration_ms) * 1_000_000)
                    start_ns = max(0, end_ns - dur_ns)
                    model_name = (
                        f"kiro/{event.model}"
                        if event.model and not event.model.startswith("kiro/")
                        else (event.model or "kiro/unknown")
                    )
                    level = "ERROR" if event.status_code >= 400 or event.error else "DEFAULT"
                    cost_usd = estimate_cost_usd(event.model, event.input_tokens, event.output_tokens)
                    tags = [
                        "kiro-gateway",
                        f"harness:{event.client}",
                        f"client:{event.client}",
                        f"endpoint:{event.endpoint}",
                        f"model:{event.model}",
                    ]
                    if event.truncated:
                        tags.append("truncated")
                    attrs: list[Dict[str, Any]] = [
                        {"key": "langfuse.observation.type", "value": {"stringValue": "generation"}},
                        {"key": "langfuse.trace.name", "value": {"stringValue": f"kiro-gateway:{event.client}"}},
                        {"key": "langfuse.trace.tags", "value": {"arrayValue": {"values": [{"stringValue": t} for t in tags]}}},
                        {"key": "langfuse.observation.model.name", "value": {"stringValue": model_name}},
                        {"key": "langfuse.observation.level", "value": {"stringValue": level}},
                        {
                            "key": "langfuse.observation.usage_details",
                            "value": {"stringValue": json.dumps({"input": event.input_tokens, "output": event.output_tokens})},
                        },
                        {"key": "langfuse.observation.metadata.source", "value": {"stringValue": "kiro-gateway"}},
                        {"key": "langfuse.observation.metadata.endpoint", "value": {"stringValue": event.endpoint}},
                    ]
                    if cost_usd > 0:
                        attrs.append({
                            "key": "langfuse.observation.cost_details",
                            "value": {"stringValue": json.dumps({"total": cost_usd})},
                        })
                    if event.error:
                        attrs.append({"key": "langfuse.observation.metadata.error", "value": {"stringValue": event.error[:500]}})

                    return {
                        "resourceSpans": [{
                            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "kiro-gateway"}}]},
                            "scopeSpans": [{
                                "scope": {"name": "kiro-gateway/telemetry"},
                                "spans": [{
                                    "traceId": trace_id,
                                    "spanId": span_id,
                                    "name": f"kiro:{event.endpoint}",
                                    "kind": 1,
                                    "startTimeUnixNano": str(start_ns),
                                    "endTimeUnixNano": str(end_ns),
                                    "attributes": attrs,
                                }],
                            }],
                        }]
                    }


                async def emit_langfuse(
                    event: UsageEvent,
                    skip_clients: Optional[Set[str]] = None,
                ) -> bool:
                    host = os.getenv("LANGFUSE_HOST", "").rstrip("/")
                    if not host:
                        return False

                    if skip_clients is None:
                        raw_skip = os.getenv("LANGFUSE_SKIP_CLIENTS", "pi,claude-cli,codex")
                        skip_clients = {item.strip().lower() for item in raw_skip.split(",") if item.strip()}

                    if event.client.lower() in skip_clients:
                        return False

                    use_otel = os.getenv("LANGFUSE_API_MODE", "").lower() in ("otel", "v4")
                    url = f"{host}/api/public/otel/v1/traces" if use_otel else f"{host}/api/public/ingestion"
                    payload = build_langfuse_otlp(event) if use_otel else {"batch": build_langfuse_batch(event)}
                    try:
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            resp = await client.post(
                                url,
                                json=payload,
                            )
                            if resp.status_code < 300:
                                return True
                            logger.debug(f"[Telemetry] Langfuse ingestion HTTP {resp.status_code}")
                            return False
                    except Exception as exc:
                        logger.debug(f"[Telemetry] failed: {exc}")
                        return False
                """
            )
        )

        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        pricing_patch = SCRIPT.parent / "patches" / "kiro-gateway-pricing.patch"
        telemetry_patch = SCRIPT.parent / "patches" / "kiro-gateway-telemetry.patch"
        for patch in (pricing_patch, telemetry_patch):
            res = subprocess.run(
                ["git", "-C", str(repo), "apply", "--check", str(patch)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"git apply --check failed for {patch.name}: {res.stderr}")
            subprocess.run(["git", "-C", str(repo), "apply", str(patch)], check=True)

        # Import the real patched modules with lightweight httpx/loguru stubs
        fake_httpx = types.ModuleType("httpx")
        fake_loguru = types.ModuleType("loguru")
        fake_loguru.logger = types.SimpleNamespace(debug=lambda *_a, **_kw: None)
        saved_modules = {k: sys.modules.get(k) for k in ("httpx", "loguru", "kiro", "kiro.pricing", "kiro.telemetry")}
        sys.path.insert(0, str(repo))
        try:
            sys.modules["httpx"] = fake_httpx
            sys.modules["loguru"] = fake_loguru
            for mod_name in ("kiro", "kiro.pricing", "kiro.telemetry"):
                sys.modules.pop(mod_name, None)
            pricing_mod = importlib.import_module("kiro.pricing")
            telemetry_mod = importlib.import_module("kiro.telemetry")

            # Verify pricing suffix stripping & helium rule against real catalog.json
            self.assertEqual(pricing_mod._strip_effort_suffixes("gemini-4-helium-xhigh"), "gemini-4-helium")
            self.assertEqual(pricing_mod._strip_effort_suffixes("claude-sonnet-5.5:thinking-max"), "claude-sonnet-5.5")
            catalog_path = SCRIPT.parent.parent.parent / "catalog.json"
            self.assertEqual(
                pricing_mod.estimate_cost_usd("kiro/gemini-4-helium-xhigh", 1_000_000, 1_000_000, catalog_file=str(catalog_path)),
                12.0,
            )

            # Verify canonical model normalization
            self.assertEqual(telemetry_mod.canonicalize_model_name("claude-sonnet-5-5"), "claude-sonnet-5.5")

            # Verify redaction catches nested/prefixed secrets and stays linear
            for raw, secret in (
                ("Error: password=hunter2value", "hunter2value"),
                ("env:API_KEY=hunter2value", "hunter2value"),
                ("DEBUG=\nDB_PASSWORD=hunter2value", "hunter2value"),
                ("cmd: TOK" + "EN=" + "sec" + "ret1234567890", "sec" + "ret1234567890"),
                ("args: --password=hunter2value", "hunter2value"),
                ("log: {password: hunter2value}", "hunter2value"),
                ("Environment:\nDB_PASSWORD=hunter2value", "hunter2value"),
                ('upstream error: password="hunter2value"', "hunter2value"),
                ("password:\n  hunter2value", "hunter2value"),
                ("password:\n\n  hunter2value", "hunter2value"),
                ("password:\n  c2VjcmV0cGFzc3dvcmQxMg==", "c2VjcmV0"),
                ("password:\n  abc:def123", "abc:def123"),
                ('{"password":\n 12345678}', "12345678"),
            ):
                redacted = telemetry_mod._redact_error_text(raw, 500)
                self.assertNotIn(secret, redacted, f"kiro patch leaked in {raw!r} -> {redacted!r}")

            for adv in ("a:" * 15_000, "a=" * 15_000):
                t0 = time.monotonic()
                telemetry_mod._redact_error_text(adv, 500)
                self.assertLess((time.monotonic() - t0) * 1000, 500)

            # Verify response validation rejects malformed/falsy errors and partialSuccess rejections
            mk_resp = lambda body: types.SimpleNamespace(text=body)
            self.assertTrue(telemetry_mod._langfuse_response_ok(mk_resp(""), False))
            self.assertTrue(telemetry_mod._langfuse_response_ok(mk_resp('{"errors": []}'), False))
            self.assertFalse(telemetry_mod._langfuse_response_ok(mk_resp('{"errors": {}}'), False))
            self.assertFalse(telemetry_mod._langfuse_response_ok(mk_resp('{"errors": false}'), False))
            self.assertFalse(telemetry_mod._langfuse_response_ok(mk_resp('{"errors": [{"id": "1"}]}'), False))
            self.assertTrue(telemetry_mod._langfuse_response_ok(mk_resp('{"partialSuccess": {"rejectedSpans": 0}}'), True))
            self.assertFalse(telemetry_mod._langfuse_response_ok(mk_resp('{"partialSuccess": {"rejectedSpans": 1}}'), True))
            self.assertFalse(telemetry_mod._langfuse_response_ok(mk_resp('{"partialSuccess": {"rejectedSpans": true}}'), True))

            # Verify OTLP payload redacts error and normalizes model
            ev = telemetry_mod.UsageEvent(
                model="kiro/claude-sonnet-5-5",
                input_tokens=100,
                output_tokens=50,
                status_code=500,
                error="Error: password=hunter2value",
                timestamp="2026-12-25T00:00:10Z",
                duration_ms=500.0,
            )
            otlp = telemetry_mod.build_langfuse_otlp(ev)
            span = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            attrs = {a["key"]: a["value"] for a in span["attributes"]}
            self.assertEqual(attrs["langfuse.observation.model.name"]["stringValue"], "kiro/claude-sonnet-5.5")
            self.assertNotIn("hunter2value", attrs["langfuse.observation.status_message"]["stringValue"])
            self.assertNotIn("hunter2value", attrs["langfuse.trace.output"]["stringValue"])
            self.assertEqual(span["status"]["code"], 2)
        finally:
            sys.path.remove(str(repo))
            for k, old in saved_modules.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old

    def _init_update_git_pair(self, *, system_role_committed: bool = True):
        """Create a real bare origin + cloned repo with pull.rebase=true and pre-patch pricing.py."""
        origin = self.root / "origin.git"
        repo = self.root / "repo"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com"), ("pull.rebase", "true")):
            subprocess.run(["git", "-C", str(repo), "config", k, v], check=True)

        kiro = repo / "kiro"
        kiro.mkdir(parents=True, exist_ok=True)
        role_line = (
            '    role: Literal["user", "assistant", "system", "developer"]  # normalize_message_roles() maps system/developer to user'
            if system_role_committed
            else '    role: Literal["user", "assistant"]'
        )
        (kiro / "models_anthropic.py").write_text(
            "\n" * 184
            + textwrap.dedent(
                f"""\
                    \"\"\"
                        content: Message content (string or list of content blocks)
                    \"\"\"

                {role_line}
                    content: Union[str, List[ContentBlock]]

                    model_config = {{"extra": "allow"}}

                # trailing section
                """
            )
        )
        (kiro / "responses_adapter.py").write_text(
            "def _flatten_tool_namespaces(declarations):\n"
            "    assistant_tool_calls: Dict[int, dict] = {}\n"
        )
        (kiro / "pricing.py").write_text(
            textwrap.dedent(
                """\
                # pinned upstream pre-patch fixture (lines 1-13)
                # 2
                # 3
                # 4
                # 5
                # 6
                # 7
                # 8
                # 9
                # 10
                # 11
                import json
                import os
                import pathlib
                import re
                from typing import Any, Optional

                _EFFORT_SUFFIX_RE = re.compile(r"(?:-(?:l|m|h|xh|low|medium|high|xhigh)|:(?:low|medium|high|xhigh))$")

                DEFAULT_PRICING_RULES: tuple[dict[str, Any], ...] = (
                    {"match": "opus-5.5|opus-5-5", "matchType": "substring", "input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0},
                    {"match": "opus-5|opus-4-6|opus-4.6", "matchType": "substring", "input": 4.0, "output": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0},
                    {"match": "sonnet", "matchType": "substring", "input": 3.0, "output": 15.0, "cacheRead": 0.3, "cacheWrite": 3.75},
                    {"match": "haiku", "matchType": "substring", "input": 0.8, "output": 4.0, "cacheRead": 0.08, "cacheWrite": 1.0},
                    {"match": "gpt-5|gpt-6", "matchType": "substring", "input": 2.0, "output": 10.0, "cacheRead": 0.2, "cacheWrite": 0.0},
                    {"match": "^gemini-4-hydrogen$", "matchType": "baseRegex", "input": 1.5, "output": 7.5, "cacheRead": 0.075, "cacheWrite": 0.0},
                    {"match": "^gemini-4-(?:argon|carbon|neon)$|^gemini-pro-orchestrator(?:$|[-@])", "matchType": "baseRegex", "input": 2.0, "output": 10.0, "cacheRead": 0.1, "cacheWrite": 0.0},
                    {"match": "^gemini-3\\\\.(?:8|7|6)-flash$", "matchType": "baseRegex", "input": 0.75, "output": 3.75, "cacheRead": 0.075, "cacheWrite": 0.75},
                    {"match": "^gemini-3\\\\.5-flash$", "matchType": "baseRegex", "input": 1.5, "output": 9.0, "cacheRead": 0.15, "cacheWrite": 1.5},
                    {"match": "^gemini-3\\\\.1-pro", "matchType": "baseRegex", "input": 2.0, "output": 12.0, "cacheRead": 0.2, "cacheWrite": 2.0},
                )


                def load_pricing_rules(catalog_file: Optional[str] = None) -> tuple[dict[str, Any], ...]:
                    p = catalog_file or os.getenv("PRICING_CATALOG_FILE")
                    if p and pathlib.Path(p).is_file():
                        data = json.loads(pathlib.Path(p).read_text(encoding="utf-8"))
                        if isinstance(data.get("pricing"), list):
                            return tuple(data["pricing"])
                    return DEFAULT_PRICING_RULES
                """
            )
            + "\n" * 44
            + textwrap.dedent(
                """\
                def estimate_cost_usd(
                    model: str,
                    input_tokens: int,
                    output_tokens: int,
                    cache_read: int = 0,
                    cache_write: int = 0,
                    catalog_file: Optional[str] = None,
                ) -> float:
                    if not (input_tokens or output_tokens or cache_read or cache_write):
                        return 0.0

                    m = (model or "").lower()
                    base = _EFFORT_SUFFIX_RE.sub("", m.rsplit("/", 1)[-1])

                    for rule in load_pricing_rules(catalog_file):
                        pattern = str(rule.get("match") or "")
                        return 0.0
                    return 0.0
                """
            )
        )
        (kiro / "telemetry.py").write_text(
            "def canonicalize_model_name(model: str) -> str:\n    return model\n"
            "def _langfuse_response_ok(resp, use_otel):\n    return True\n"
            "def _redact_error_window(text, limit):\n    return text\n"
            "def _redact_error_name_values(text, head, value):\n    return text\n"
        )
        (repo / "README.md").write_text("initial\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True)
        subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True)
        return origin, repo

    def _run_cmd_update_real_git(self, repo: pathlib.Path, workdir: pathlib.Path | None = None):
        (self.home / ".env.kiro-gateway").write_text("A=1\n")
        cd_prefix = f'cd "{workdir}"\n            ' if workdir is not None else ""
        return self._run_real_fix_guard(
            f"""
            require_docker() {{ :; }}
            resolve_build_path() {{ :; }}
            build_path() {{ echo "{repo}"; }}
            render_env_file() {{ echo "A=1" > "$HOME/.env.kiro-gateway"; }}
            build_image() {{ git -C "{repo}" rev-parse --short HEAD; }}
            read_state() {{ git -C "{repo}" rev-parse --short HEAD; }}
            image_exists() {{ return 0; }}
            start_container() {{ :; }}
            write_state() {{ :; }}
            {cd_prefix}cmd_update
            """,
            {"SKIP_HEALTH_PROBE": "1"},
        )

    def test_update_succeeds_with_pull_rebase_and_tracked_patches_applied(self):
        _origin, repo = self._init_update_git_pair()
        pricing_patch = SCRIPT.parent / "patches" / "kiro-gateway-pricing.patch"
        subprocess.run(["git", "-C", str(repo), "apply", str(pricing_patch)], check=True)

        r = self._run_cmd_update_real_git(repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("def _strip_effort_suffixes(", (repo / "kiro" / "pricing.py").read_text())

    def test_update_pulls_upstream_commit_of_tracked_patch_and_leaves_tree_clean(self):
        origin, repo = self._init_update_git_pair()
        pricing_patch = SCRIPT.parent / "patches" / "kiro-gateway-pricing.patch"
        subprocess.run(["git", "-C", str(repo), "apply", str(pricing_patch)], check=True)

        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com")):
            subprocess.run(["git", "-C", str(other), "config", k, v], check=True)
        subprocess.run(["git", "-C", str(other), "apply", str(pricing_patch)], check=True)
        subprocess.run(["git", "-C", str(other), "commit", "-aq", "-m", "commit pricing patch"], check=True)
        subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)
        expected_head = subprocess.run(
            ["git", "-C", str(other), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()

        r = self._run_cmd_update_real_git(repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        actual_head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        self.assertEqual(actual_head, expected_head)
        status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True
        ).stdout.strip()
        self.assertEqual(status, "", "working tree should be clean once upstream commits the patch")
        self.assertIn("Fix-guard: pricing suffix stripping and helium rule present.", r.stdout)

    def test_update_does_not_revert_committed_patch_when_file_has_unrelated_edit(self):
        origin, repo = self._init_update_git_pair(system_role_committed=True)
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com")):
            subprocess.run(["git", "-C", str(other), "config", k, v], check=True)
        (other / "README.md").write_text("updated upstream\n")
        subprocess.run(["git", "-C", str(other), "commit", "-aq", "-m", "update readme"], check=True)
        subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)

        models_file = repo / "kiro" / "models_anthropic.py"
        models_file.write_text(models_file.read_text() + "# local note\n")

        r = self._run_cmd_update_real_git(repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        content = models_file.read_text()
        self.assertIn('"system"', content, "committed patch in HEAD must not be reverted")
        self.assertIn("# local note", content, "unrelated local edit must be preserved")
        self.assertIn("Fix-guard: role accepts system present.", r.stdout)
        self.assertNotIn("Fix-guard: role accepts system missing", r.stdout)

    def test_update_restores_unwound_tracked_patches_when_git_pull_fails(self):
        origin, repo = self._init_update_git_pair()
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com")):
            subprocess.run(["git", "-C", str(other), "config", k, v], check=True)
        (other / "README.md").write_text("upstream diverged\n")
        subprocess.run(["git", "-C", str(other), "commit", "-aq", "-m", "upstream diverge"], check=True)
        subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)

        (repo / "README.md").write_text("local diverged\n")
        subprocess.run(["git", "-C", str(repo), "commit", "-aq", "-m", "local diverge"], check=True)

        pricing_patch = SCRIPT.parent / "patches" / "kiro-gateway-pricing.patch"
        subprocess.run(["git", "-C", str(repo), "apply", str(pricing_patch)], check=True)
        before_diff = subprocess.run(
            ["git", "-C", str(repo), "diff", "kiro/pricing.py"], capture_output=True, text=True, check=True
        ).stdout

        r = self._run_cmd_update_real_git(repo)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("git pull failed", r.stderr)
        self.assertNotIn("cannot pull with rebase", r.stderr)
        after_diff = subprocess.run(
            ["git", "-C", str(repo), "diff", "kiro/pricing.py"], capture_output=True, text=True, check=True
        ).stdout
        self.assertEqual(after_diff, before_diff, "unwound tracked patch must be restored after pull failure")

    def test_update_still_fails_when_unrelated_dirty_file_conflicts_with_upstream(self):
        origin, repo = self._init_update_git_pair()
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com")):
            subprocess.run(["git", "-C", str(other), "config", k, v], check=True)
        (other / "README.md").write_text("upstream change\n")
        subprocess.run(["git", "-C", str(other), "commit", "-aq", "-m", "readme upstream"], check=True)
        subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)

        (repo / "README.md").write_text("local edit\n")

        r = self._run_cmd_update_real_git(repo)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("git pull failed", r.stderr)
        self.assertNotIn("cannot pull with rebase", r.stderr)
        self.assertEqual((repo / "README.md").read_text(), "local edit\n")

    def test_update_unwinds_tracked_patch_when_invoked_from_git_subdir(self):
        origin, repo = self._init_update_git_pair()
        pricing_patch = SCRIPT.parent / "patches" / "kiro-gateway-pricing.patch"
        subprocess.run(["git", "-C", str(repo), "apply", str(pricing_patch)], check=True)

        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        for k, v in (("user.name", "Test"), ("user.email", "test@example.com")):
            subprocess.run(["git", "-C", str(other), "config", k, v], check=True)
        subprocess.run(["git", "-C", str(other), "apply", str(pricing_patch)], check=True)
        subprocess.run(["git", "-C", str(other), "commit", "-aq", "-m", "commit pricing patch"], check=True)
        subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)

        # Invoke from inside an unrelated git subdirectory (e.g. scripts/ under run-tests.py);
        # git apply --numstat without -C $repo applies the caller's subdir prefix and drops kiro/pricing.py.
        caller_sub = self.root / "caller-repo" / "sub"
        caller_sub.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(caller_sub.parent)], check=True)
        r = self._run_cmd_update_real_git(repo, workdir=caller_sub)
        self.assertEqual(r.returncode, 0, r.stderr)
        status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True
        ).stdout.strip()
        self.assertEqual(status, "")


if __name__ == "__main__":
    unittest.main()
