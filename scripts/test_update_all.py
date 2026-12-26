import importlib.util
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("bump", HERE / "bump-external-skills.py")
bump_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bump_mod)

OLD = "a" * 40
NEW = "b" * 40
CFG = '{\n  "profiles": {\n    "private": {\n      "externalSkills": [\n        {"name": "obsidian", "repo": "o/skills", "ref": "%s"}\n      ]\n    }\n  }\n}\n' % OLD


class TestBump(unittest.TestCase):
    def test_moves_the_pin_in_json(self):
        text, changes = bump_mod.bump(CFG, lambda repo: NEW)
        self.assertEqual(changes, [("obsidian", OLD, NEW)])
        self.assertEqual(json.loads(text)["profiles"]["private"]["externalSkills"][0]["ref"], NEW)

    def test_no_change_when_already_at_head(self):
        text, changes = bump_mod.bump(CFG, lambda repo: OLD)
        self.assertEqual((text, changes), (CFG, []))

    def test_bumps_shared_pins_across_multiple_profiles(self):
        shared = json.dumps({
            "profiles": {
                "work": {"externalSkills": [{"name": "obsidian", "repo": "o/skills", "ref": OLD}]},
                "private": {"externalSkills": [{"name": "obsidian", "repo": "o/skills", "ref": OLD}]},
            }
        })
        calls = []
        text, changes = bump_mod.bump(shared, lambda repo: (calls.append(repo), NEW)[1])
        self.assertEqual(calls, ["o/skills"])
        self.assertEqual(len(changes), 2)
        parsed = json.loads(text)
        self.assertEqual(parsed["profiles"]["work"]["externalSkills"][0]["ref"], NEW)
        self.assertEqual(parsed["profiles"]["private"]["externalSkills"][0]["ref"], NEW)

    def test_skips_entries_with_an_unsafe_repo_name(self):
        bad = CFG.replace("o/skills", "../x; rm")
        _, changes = bump_mod.bump(bad, lambda repo: self.fail("must not resolve"))
        self.assertEqual(changes, [])


class TestUpdateAllScript(unittest.TestCase):
    """Runs a copy of update-all.sh next to stub steps, so nothing real is pulled, installed or restarted."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name)
        self.scripts = self.home / "scripts"
        (self.scripts / "kiro-gateway").mkdir(parents=True)
        (self.scripts / "kiro-acp").mkdir()
        (self.scripts / "update-all.sh").write_text((HERE / "update-all.sh").read_text())
        self.log = self.home / "calls.log"
        for rel, rc in (("sync-host.py", 0), ("bump-external-skills.py", 0), ("kiro-gateway/kiro-gateway.sh", 0), ("kiro-acp/kiro-acp.sh", 0)):
            self.stub(rel, rc)
        for module in ('host_local.py', 'agentfs.py'):
            (self.scripts / module).write_text((HERE / module).read_text())
        self.agent = self.home / ".pi" / "agent"
        self.agent.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def stub(self, rel, rc):
        f = self.scripts / rel
        if rel.endswith(".py"):
            f.write_text(f"import sys\nopen({str(self.log)!r}, 'a').write({rel!r} + ' ' + ' '.join(sys.argv[1:]) + '\\n')\nsys.exit({rc})\n")
        else:
            f.write_text(f"#!/usr/bin/env bash\necho \"{rel} $*\" >> {self.log}\nexit {rc}\n")
        f.chmod(0o755)

    def fake_clis(self, failing=()):
        self.bin = self.home / "bin"
        self.bin.mkdir(exist_ok=True)
        for c in ("claude", "codex", "agy", "kiro-cli"):
            f = self.bin / c
            rc = 1 if c in failing else 0
            f.write_text(f"#!/bin/sh\n[ \"$1\" = --version ] && {{ echo {c} 1.0.0; exit 0; }}\necho \"{c} $*\" >> {self.log}\nread -r _answer\nexit {rc}\n")
            f.chmod(0o755)
        for m in ("test_outside_agent_permissions", "test_outside_agent_sandbox"):
            (self.scripts / f"{m}.py").write_text(
                f"import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        open({str(self.log)!r}, 'a').write('{m}\\n')\nif __name__ == '__main__':\n    unittest.main()\n"
            )

    def run_script(self, *args):
        path = f"{self.bin}:/usr/bin:/bin" if hasattr(self, "bin") else "/usr/bin:/bin"
        env = dict(os.environ, HOME=str(self.home), PI_CODING_AGENT_DIR=str(self.agent), PATH=path)
        # An open pipe nobody writes to behaves like a terminal waiting for a keypress: a CLI that reads stdin hangs.
        rfd, wfd = os.pipe()
        try:
            r = subprocess.run(["bash", str(self.scripts / "update-all.sh"), *args], stdin=rfd, capture_output=True, text=True, env=env, timeout=30)
        finally:
            os.close(rfd)
            os.close(wfd)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return r, calls

    def test_check_mode_only_previews_and_touches_no_service(self):
        r, calls = self.run_script("--check", "--bump-external")
        self.assertIn("preview only", r.stdout)
        self.assertEqual([c.split()[0] for c in calls], ["sync-host.py", "bump-external-skills.py"])
        self.assertTrue(all("--check" in c for c in calls))

    def test_absent_gateway_and_acp_are_skipped_not_failed(self):
        r, calls = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls, ["sync-host.py --pull --apply"])

    def test_installed_services_are_updated_and_bump_runs_after_pull(self):
        (self.agent / "kiro-gateway.state").write_text("x")
        (self.agent / "kiro-acp" / ".git").mkdir(parents=True)
        r, calls = self.run_script()
        self.assertEqual(calls, ["sync-host.py --pull --apply", "kiro-gateway/kiro-gateway.sh update", "kiro-acp/kiro-acp.sh update"])
        self.log.unlink()
        _, calls = self.run_script("--bump-external")
        self.assertEqual(
            [c.strip() for c in calls[:3]],
            ["sync-host.py --pull --apply", "bump-external-skills.py", "sync-host.py --apply"],
        )

    def test_explicit_kiro_mode_overrides_state(self):
        config = self.agent / 'host-local.json'
        config.write_text(json.dumps({'kiroGateway': {'mode': 'local'}}))
        r, calls = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('kiro-gateway/kiro-gateway.sh update', calls)
        self.log.unlink()
        (self.agent / 'kiro-gateway.state').write_text('x')
        config.write_text(json.dumps({'kiroGateway': {'mode': 'none'}}))
        r, calls = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('kiro-gateway/kiro-gateway.sh update', calls)

    def test_sync_refusal_stops_updates(self):
        self.stub('sync-host.py', 2)
        (self.agent / 'kiro-gateway.state').write_text('x')
        r, calls = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls, ['sync-host.py --pull --apply'])

    def test_help_strips_comment_prefixes(self):
        r, _ = self.run_script("--help")
        self.assertEqual(r.returncode, 0)
        self.assertFalse(any(line.startswith("#") for line in r.stdout.splitlines()))

    def test_a_failing_step_does_not_stop_later_steps_and_fails_the_run(self):
        (self.agent / "kiro-gateway.state").write_text("x")
        (self.agent / "kiro-acp" / ".git").mkdir(parents=True)
        self.stub("kiro-gateway/kiro-gateway.sh", 1)
        r, calls = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("kiro-acp/kiro-acp.sh update", calls)
        self.assertIn("FAILED: update kiro-gateway", r.stderr)

    def test_clis_flag_upgrades_each_cli_then_runs_the_permission_tests(self):
        self.fake_clis()
        r, calls = self.run_script("--clis")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls[1:6], ["claude update", "codex update", "agy update", "kiro-cli update --non-interactive", "test_outside_agent_permissions"])
        self.assertIn("claude: claude 1.0", r.stdout)

    def test_clis_are_untouched_without_the_flag(self):
        self.fake_clis()
        _, calls = self.run_script()
        self.assertEqual(calls, ["sync-host.py --pull --apply"])

    def test_one_failing_cli_does_not_skip_the_others_or_the_tests(self):
        self.fake_clis(failing=("codex",))
        r, calls = self.run_script("--clis")
        self.assertEqual(r.returncode, 1)
        self.assertIn("agy update", calls)
        self.assertIn("test_outside_agent_sandbox", calls)
        self.assertIn("update CLIs", r.stderr)

    def test_check_prints_current_and_latest_and_never_installs(self):
        self.fake_clis()
        npm = self.bin / "npm"
        npm.write_text('#!/bin/sh\n[ "$1" = view ] && case "$2" in @anthropic-ai/claude-code) echo 2.0.0;; @openai/codex) echo 1.0.0;; *) echo 3.0.0;; esac\n')
        npm.chmod(0o755)
        r, calls = self.run_script("--check")
        rows = {l.split()[0]: l.split() for l in r.stdout.splitlines() if l.startswith("   ") and len(l.split()) >= 4}
        self.assertEqual(rows["claude"][1:3], ["1.0.0", "2.0.0"])
        self.assertIn("UPDATE", r.stdout.split("claude", 1)[1].splitlines()[0])
        self.assertEqual(rows["codex"][1:4], ["1.0.0", "1.0.0", "up"])
        self.assertEqual(rows["agy"][2], "?")
        self.assertNotIn("claude update", calls)
        self.assertNotIn("codex update", calls)

    def test_check_preserves_prereleases(self):
        self.fake_clis()
        (self.bin / "claude").write_text('#!/bin/sh\n[ "$1" = --version ] && { echo "1.0.0-beta.1 (Claude Code)"; exit 0; }\n')
        (self.bin / "claude").chmod(0o755)
        npm = self.bin / "npm"
        npm.write_text('#!/bin/sh\n[ "$1" = view ] && echo 1.0.0\n')
        npm.chmod(0o755)
        r, _ = self.run_script("--check")
        claude_line = next(l for l in r.stdout.splitlines() if l.strip().startswith("claude "))
        self.assertIn("1.0.0-beta.1", claude_line)
        self.assertIn("UPDATE AVAILABLE", claude_line)

    def test_check_reports_kiro_latest_as_unknown_without_running_its_updater(self):
        self.fake_clis()
        r, calls = self.run_script("--check")
        kiro_line = next(l for l in r.stdout.splitlines() if l.strip().startswith("kiro-cli "))
        self.assertEqual(kiro_line.split()[1:3], ["1.0.0", "?"])
        self.assertFalse(any(c.startswith("kiro-cli") for c in calls), calls)

    def test_failed_kiro_update_on_macos_points_to_app_management(self):
        self.fake_clis(failing=("kiro-cli",))
        uname = self.bin / "uname"
        uname.write_text("#!/bin/sh\necho Darwin\n")
        uname.chmod(0o755)
        r, _ = self.run_script("--clis")
        self.assertEqual(r.returncode, 1)
        self.assertIn("App Management", r.stderr)

    def test_check_marks_missing_tools_and_unreachable_registry(self):
        r, _ = self.run_script("--check")
        self.assertRegex(r.stdout, r"kiro-cli\s+-\s+-\s+not installed")

    def test_unknown_option_exits_2(self):
        self.assertEqual(self.run_script("--nope")[0].returncode, 2)


if __name__ == "__main__":
    unittest.main()
