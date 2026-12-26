#!/usr/bin/env python3
"""Lifecycle tests for scripts/kiro-gateway/kiro-gateway.sh with docker and git stubbed out."""

import os
import pathlib
import subprocess
import tempfile
import textwrap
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

        # Newline injection in LANGFUSE_SKIP_CLIENTS must abort loudly.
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


if __name__ == "__main__":
    unittest.main()
