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

    def test_key_file_is_not_written_through_a_symlink_and_source_line_survives_odd_home(self):
        victim = self.root / "victim.rc"
        victim.write_text("keep me\n")
        (self.home / ".kiro-gateway-proxy-key.sh").symlink_to(victim)
        body = """
        command() { if [[ "$2" == "security" || "$2" == "secret-tool" ]]; then return 1; fi; builtin command "$@"; }
        export KIRO_PROXY_KEY=secret
        store_proxy_key >/dev/null 2>&1
        """
        r = self.run_bash(body)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(victim.read_text(), "keep me\n")
        key_file = self.home / ".kiro-gateway-proxy-key.sh"
        self.assertFalse(key_file.is_symlink())
        self.assertIn("secret", key_file.read_text())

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

    def test_headless_key_fallback_writes_private_file_without_duplicate_sourcing(self):
        body = """
        security() { return 127; }
        command() { if [[ "$2" == "security" || "$2" == "secret-tool" ]]; then return 1; fi; builtin command "$@"; }
        export KIRO_PROXY_KEY='k"ey $(touch /tmp/pwned-by-test)'
        store_proxy_key >/dev/null 2>&1
        store_proxy_key >/dev/null 2>&1
        stat -f %Lp "$HOME/.kiro-gateway-proxy-key.sh" 2>/dev/null || stat -c %a "$HOME/.kiro-gateway-proxy-key.sh"
        grep -c "kiro-gateway-proxy-key.sh" "$HOME/.zshrc.local"
        """
        r = self.run_bash(body)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.strip().splitlines()
        self.assertEqual(lines[-2], "600")
        self.assertEqual(lines[-1], "1")
        self.assertFalse(pathlib.Path("/tmp/pwned-by-test").exists())
        sourced = subprocess.run(["bash", "-c", f'source "{self.home}/.kiro-gateway-proxy-key.sh"; printf %s "$KIRO_PROXY_KEY"'], capture_output=True, text=True)
        self.assertEqual(sourced.stdout, 'k"ey $(touch /tmp/pwned-by-test)')


if __name__ == "__main__":
    unittest.main()
