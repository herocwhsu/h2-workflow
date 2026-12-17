#!/usr/bin/env python3
"""credstore / agent-cred: neutral namespace, legacy fallback, copy-only migration."""

import io
import json
import os
import pathlib
import shlex
import stat
import sys
import tempfile
import unittest
import unittest.mock
import contextlib

CRED_DIR = pathlib.Path(__file__).resolve().parent / "credentials"
sys.path.insert(0, str(CRED_DIR))
import agent_cred  # noqa: E402
import credstore  # noqa: E402

FAKE_SECURITY = r'''#!/usr/bin/env python3
import json, os, shlex, sys
store_path, log = os.environ["FAKE_STORE"], os.environ["FAKE_LOG"]
db = json.load(open(store_path)) if os.path.exists(store_path) else {}
open(log, "a").write(" ".join(sys.argv[1:]) + "\n")
def save(): json.dump(db, open(store_path, "w"))
def opt(args, flag):
    return args[args.index(flag) + 1]
def run(args):
    cmd = args[0]
    if os.environ.get("FAKE_LOCKED"):
        sys.exit(36)
    if os.environ.get("FAKE_HANG"):
        import time; time.sleep(5)
    if cmd == "find-generic-password":
        key = opt(args, "-s") + "|" + opt(args, "-a")
        if key not in db: sys.exit(44)
        if "-g" in args:
            v = db[key]
            if all(32 <= ord(c) < 127 for c in v):
                sys.stderr.write('password: "%s"\n' % v)
            else:
                sys.stderr.write('password: 0x%s  "..."\n' % v.encode().hex().upper())
            sys.exit(0)
        print(db[key]); sys.exit(0)
    if cmd == "add-generic-password":
        db[opt(args, "-s") + "|" + opt(args, "-a")] = opt(args, "-w"); save(); return
    if cmd == "delete-generic-password":
        key = opt(args, "-s") + "|" + opt(args, "-a")
        if key not in db: sys.exit(44)
        del db[key]; save(); return
    if cmd == "dump-keychain":
        if os.environ.get("FAKE_DUMP_FAIL"): sys.exit(36)
        for key in db:
            s, a = key.split("|")
            print('keychain: "/x"\nattributes:\n    "acct"<blob>="%s"\n    "svce"<blob>="%s"' % (a, s))
        return
    sys.exit(2)
if sys.argv[1] == "-i":
    for line in sys.stdin.read().splitlines():
        run(shlex.split(line))
else:
    run(sys.argv[1:])
'''

FAKE_SECRET_TOOL = r'''#!/usr/bin/env python3
import json, os, sys
store_path = os.environ["FAKE_STORE_SECRET_TOOL"]
db = json.load(open(store_path)) if os.path.exists(store_path) else {}
a = sys.argv[1:]
if os.environ.get("FAKE_ST_BROKEN"):
    sys.stderr.write("secret-tool: Cannot autolaunch D-Bus without X11\n"); sys.exit(1)
def attrs(args):
    return dict(zip(args[0::2], args[1::2]))
if a[0] == "lookup":
    k = attrs(a[1:]); key = k["service"] + "|" + k["username"]
    if key not in db: sys.exit(1)
    sys.stdout.write(db[key]); sys.exit(0)
if a[0] == "store":
    k = attrs([x for x in a[1:] if not x.startswith("--")]); db[k["service"] + "|" + k["username"]] = sys.stdin.read()
    json.dump(db, open(store_path, "w")); sys.exit(0)
if a[0] == "clear":
    k = attrs(a[1:]); key = k["service"] + "|" + k["username"]
    if key not in db: sys.exit(1)
    del db[key]; json.dump(db, open(store_path, "w")); sys.exit(0)
sys.exit(2)
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = pathlib.Path(self.tmp.name)
        self.bin = t / "bin"
        self.bin.mkdir()
        for name, body in (("security", FAKE_SECURITY), ("secret-tool", FAKE_SECRET_TOOL)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.agent = t / "agent"
        self.agent.mkdir()
        self.log = t / "security.log"
        patcher = unittest.mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "PI_CODING_AGENT_DIR": str(self.agent),
            "FAKE_STORE": str(t / "keychain.json"),
            "FAKE_STORE_SECRET_TOOL": str(t / "secret-tool.json"),
            "FAKE_LOG": str(self.log),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("FAKE_LOCKED", None)
        os.environ.pop("AGENT_CRED_BACKENDS", None)

    def use(self, backend):
        os.environ["AGENT_CRED_BACKENDS"] = backend

    def seed_keychain(self, svc, account, secret):
        p = pathlib.Path(os.environ["FAKE_STORE"])
        db = json.loads(p.read_text()) if p.exists() else {}
        db[f"{svc}|{account}"] = secret
        p.write_text(json.dumps(db))

    def keychain(self):
        p = pathlib.Path(os.environ["FAKE_STORE"])
        return json.loads(p.read_text()) if p.exists() else {}


class TestLookup(Base):
    def test_namespace_is_neutral_and_legacy_is_the_old_repo_name(self):
        self.assertEqual(credstore.NAMESPACE, "common.agents")
        self.assertEqual(credstore.LEGACY_NAMESPACES, ("agent-skills-setup",))

    def test_primary_wins_and_legacy_is_used_only_when_primary_is_missing(self):
        self.use("keychain")
        self.seed_keychain("agent-skills-setup:gemini", "me", "old")
        self.assertEqual(credstore.get("gemini", "me"), "old")
        self.seed_keychain("common.agents:gemini", "me", "new")
        self.assertEqual(credstore.get("gemini", "me"), "new")
        self.assertIsNone(credstore.get("gemini", "someone-else"))

    def test_a_locked_keychain_is_an_error_not_a_reason_to_try_the_legacy_name(self):
        self.use("keychain")
        self.seed_keychain("agent-skills-setup:gemini", "me", "old")
        os.environ["FAKE_LOCKED"] = "1"
        with self.assertRaises(credstore.CredError):
            credstore.get("gemini", "me")

    def test_secret_tool_and_file_backends_fall_back_the_same_way(self):
        self.use("secret-tool")
        pathlib.Path(os.environ["FAKE_STORE_SECRET_TOOL"]).write_text(json.dumps({"agent-skills-setup:k|proxy-key": "st"}))
        self.assertEqual(credstore.get("k", "proxy-key"), "st")
        self.use("file")
        (self.agent / "credentials.json").write_text(json.dumps({"agent-skills-setup:k:proxy-key": "fl"}))
        self.assertEqual(credstore.get("k", "proxy-key"), "fl")


class TestWrites(Base):
    def test_put_writes_the_primary_namespace_only_and_keeps_the_secret_off_argv(self):
        self.use("keychain")
        credstore.put("jira", "bob", 'p@ss "quoted" \\back')
        self.assertEqual(self.keychain(), {"common.agents:jira|bob": 'p@ss "quoted" \\back'})
        self.assertNotIn("p@ss", self.log.read_text())

    def test_file_backend_is_created_0600(self):
        self.use("file")
        credstore.put("jira", "bob", "s3cret")
        self.assertEqual(stat.S_IMODE((self.agent / "credentials.json").stat().st_mode), 0o600)

    def test_delete_clears_every_namespace_so_a_legacy_copy_cannot_come_back(self):
        self.use("keychain")
        self.seed_keychain("agent-skills-setup:g", "me", "old")
        self.seed_keychain("common.agents:g", "me", "new")
        self.assertTrue(credstore.delete("g", "me"))
        self.assertIsNone(credstore.get("g", "me"))
        self.assertEqual(self.keychain(), {})


class TestKeychainWriteSafety(Base):
    def setUp(self):
        super().setUp()
        self.use("keychain")

    def test_a_newline_in_the_secret_is_stored_verbatim_and_never_runs_as_a_second_command(self):
        credstore.put("svc", "acct", "line1\ndelete-generic-password -s common.agents:victim -a x")
        self.seed_keychain("common.agents:victim", "x", "keep")
        credstore.put("svc2", "acct", "a\nb")
        db = self.keychain()
        self.assertEqual(db["common.agents:svc|acct"], "line1\ndelete-generic-password -s common.agents:victim -a x")
        self.assertEqual(db["common.agents:victim|x"], "keep")

    def test_long_secrets_are_stored_whole_instead_of_split_by_security_i(self):
        secret = "A" * 5000
        credstore.put("svc", "acct", secret)
        self.assertEqual(self.keychain()["common.agents:svc|acct"], secret)

    def test_control_characters_in_names_and_nul_in_secrets_are_refused(self):
        for svc, account, secret in (
            ("svc\nlist-keychains", "acct", "s"),
            ("svc", "acct\nx", "s"),
            ("svc", "acct", "nul\x00byte"),
        ):
            with self.subTest(svc=svc, account=account), self.assertRaises(credstore.CredError):
                credstore.put(svc, account, secret)
        self.assertEqual(self.keychain(), {})

    def test_quotes_and_backslashes_in_names_cannot_inject_flags_and_round_trip(self):
        credstore.put("svc", 'CORP\\user" -A -l "pwned', "s3cret")
        self.assertEqual(list(self.keychain()), ['common.agents:svc|CORP\\user" -A -l "pwned'])
        self.assertEqual(credstore.get("svc", 'CORP\\user" -A -l "pwned'), "s3cret")

    def test_multiline_and_non_ascii_secrets_round_trip_even_though_security_w_prints_hex(self):
        for secret in ("line1\nline2", "p\u00e4ssw\u00f6rd", "a" * 5000):
            credstore.put("svc", "acct", secret)
            self.assertEqual(credstore.get("svc", "acct"), secret)

    def test_a_secret_that_grows_past_the_inline_limit_once_escaped_goes_via_argv(self):
        secret = '"' * 2500
        credstore.put("svc", "acct", secret)
        self.assertEqual(self.keychain()["common.agents:svc|acct"], secret)
        self.assertNotIn("-i\n", self.log.read_text() + "\n")

    def test_a_timeout_never_puts_the_secret_in_the_error(self):
        os.environ["FAKE_HANG"] = "1"
        with unittest.mock.patch.object(credstore, "_TIMEOUT_S", 0.3), self.assertRaises(credstore.CredError) as ctx:
            credstore.put("svc", "acct", "line1\nTOPSECRET")
        self.assertNotIn("TOPSECRET", str(ctx.exception))

    def test_a_plain_secret_never_reaches_argv(self):
        credstore.put("svc", "acct", "plain-secret-1")
        self.assertNotIn("plain-secret-1", self.log.read_text())


class TestErrorsAreNotNotFound(Base):
    def test_delete_on_a_locked_keychain_raises_and_still_clears_the_other_backend(self):
        self.use("keychain,file")
        self.seed_keychain("common.agents:g", "me", "kc")
        (self.agent / "credentials.json").write_text(json.dumps({"common.agents:g:me": "f"}))
        os.environ["FAKE_LOCKED"] = "1"
        with self.assertRaises(credstore.CredError):
            credstore.delete("g", "me")
        self.assertEqual(json.loads((self.agent / "credentials.json").read_text()), {})
        self.assertEqual(self.keychain(), {"common.agents:g|me": "kc"})

    def test_a_broken_secret_tool_does_not_hide_a_value_in_the_next_backend(self):
        self.use("secret-tool,file")
        os.environ["FAKE_ST_BROKEN"] = "1"
        (self.agent / "credentials.json").write_text(json.dumps({"common.agents:g:me": "from-file"}))
        self.assertEqual(credstore.get("g", "me"), "from-file")

    def test_when_nothing_is_found_and_a_backend_failed_get_raises_instead_of_reporting_not_found(self):
        self.use("secret-tool,file")
        os.environ["FAKE_ST_BROKEN"] = "1"
        with self.assertRaises(credstore.CredError):
            credstore.get("g", "me")

    def test_a_failing_dump_keychain_is_an_error_not_an_empty_list(self):
        self.use("keychain")
        os.environ["FAKE_DUMP_FAIL"] = "1"
        with self.assertRaises(credstore.CredError):
            credstore.entries()

    def test_a_backend_override_that_selects_nothing_is_a_clear_error(self):
        self.use("bogus")
        for call in (lambda: credstore.put("a", "b", "c"), lambda: credstore.get("a", "b")):
            with self.assertRaises(credstore.CredError):
                call()


class TestStaleLegacyIsNeverReturned(Base):
    def test_a_locked_keychain_makes_a_legacy_file_value_untrustworthy(self):
        self.use("keychain,file")
        self.seed_keychain("common.agents:jira", "u", "rotated")
        (self.agent / "credentials.json").write_text(json.dumps({"agent-skills-setup:jira:u": "stale"}))
        os.environ["FAKE_LOCKED"] = "1"
        with self.assertRaises(credstore.CredError):
            credstore.get("jira", "u")


class TestMigrate(Base):
    def test_check_reports_pending_and_changes_nothing_then_apply_copies_without_deleting(self):
        self.use("file")
        (self.agent / "credentials.json").write_text(json.dumps({
            "agent-skills-setup:a:u": "1", "agent-skills-setup:b:u": "legacy-b", "common.agents:b:u": "primary-b",
        }))
        before = (self.agent / "credentials.json").read_text()
        r = credstore.migrate(apply=False, include_keychain=False)
        self.assertEqual(r["pending"], ["agent-skills-setup:a [u]"])
        self.assertEqual((self.agent / "credentials.json").read_text(), before)
        r = credstore.migrate(apply=True, include_keychain=False)
        self.assertEqual(r["copied"], ["agent-skills-setup:a [u]"])
        self.assertEqual(r["skipped"], ["agent-skills-setup:b [u]"])
        data = json.loads((self.agent / "credentials.json").read_text())
        self.assertEqual(data["common.agents:a:u"], "1")
        self.assertEqual(data["common.agents:b:u"], "primary-b")
        self.assertEqual(data["agent-skills-setup:a:u"], "1")
        self.assertEqual(credstore.migrate(apply=True, include_keychain=False)["copied"], [])

    def test_keychain_items_are_only_listed_until_include_keychain_is_given(self):
        self.use("keychain")
        self.seed_keychain("agent-skills-setup:gemini", "me", "k")
        r = credstore.migrate(apply=True, include_keychain=False)
        self.assertEqual(r["pending"], ["agent-skills-setup:gemini [me]"])
        self.assertEqual(list(self.keychain()), ["agent-skills-setup:gemini|me"])
        self.assertNotIn("find-generic-password -s agent-skills-setup", self.log.read_text())
        r = credstore.migrate(apply=True, include_keychain=True)
        self.assertEqual(r["copied"], ["agent-skills-setup:gemini [me]"])
        self.assertEqual(self.keychain()["common.agents:gemini|me"], "k")
        self.assertIn("agent-skills-setup:gemini|me", self.keychain())


class TestMigratePrecedence(Base):
    def test_a_stale_legacy_file_entry_never_outranks_a_current_legacy_keychain_item(self):
        self.use("keychain,file")
        self.seed_keychain("agent-skills-setup:g", "me", "current")
        (self.agent / "credentials.json").write_text(json.dumps({"agent-skills-setup:g:me": "stale"}))
        r = credstore.migrate(apply=True, include_keychain=False)
        self.assertEqual(r["pending"], ["agent-skills-setup:g [me]"])
        self.assertEqual(credstore.get("g", "me"), "current")
        credstore.migrate(apply=True, include_keychain=True)
        self.assertEqual(credstore.get("g", "me"), "current")

    def test_items_can_be_named_for_backends_that_cannot_be_enumerated(self):
        self.use("secret-tool")
        pathlib.Path(os.environ["FAKE_STORE_SECRET_TOOL"]).write_text(json.dumps({"agent-skills-setup:kiro-gateway|proxy-key": "st"}))
        r = credstore.migrate(apply=False, include_keychain=False, extra=[("kiro-gateway", "proxy-key")])
        self.assertEqual(r["pending"], ["agent-skills-setup:kiro-gateway [proxy-key]"])
        r = credstore.migrate(apply=True, include_keychain=False, extra=[("kiro-gateway", "proxy-key")])
        self.assertEqual(r["copied"], ["agent-skills-setup:kiro-gateway [proxy-key]"])
        db = json.loads(pathlib.Path(os.environ["FAKE_STORE_SECRET_TOOL"]).read_text())
        self.assertEqual(db["common.agents:kiro-gateway|proxy-key"], "st")
        self.assertEqual(db["agent-skills-setup:kiro-gateway|proxy-key"], "st")


class TestCli(Base):
    def run_cli(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            rc = agent_cred.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_put_get_roundtrip_and_get_of_a_missing_item_exits_1(self):
        self.use("file")
        self.assertEqual(self.run_cli("get", "x", "u")[0], 1)
        self.assertEqual(self.run_cli("put", "x", "u", stdin="topsecret\n")[0], 0)
        self.assertEqual(self.run_cli("get", "x", "u")[1], "topsecret")
        self.assertEqual(self.run_cli("put", "x", "u", stdin="\n")[0], 2)

    def test_list_never_prints_a_secret_and_migrate_check_exits_10_when_pending(self):
        self.use("file")
        (self.agent / "credentials.json").write_text(json.dumps({"agent-skills-setup:g:me": "SENTINEL"}))
        rc, out, err = self.run_cli("list")
        self.assertEqual(rc, 0)
        self.assertIn("agent-skills-setup:g  [me]", out)
        self.assertNotIn("SENTINEL", out + err)
        rc, out, err = self.run_cli("migrate")
        self.assertEqual(rc, 10)
        self.assertNotIn("SENTINEL", out + err)
        self.assertEqual(self.run_cli("migrate", "--apply")[0], 0)

    def test_a_locked_keychain_exits_3_with_no_secret_output(self):
        self.use("keychain")
        os.environ["FAKE_LOCKED"] = "1"
        rc, out, err = self.run_cli("get", "g", "me")
        self.assertEqual((rc, out), (3, ""))


class TestShellFace(Base):
    REPO = CRED_DIR.parent.parent

    def sh(self, script, strict=False):
        import subprocess
        env = dict(os.environ, HOME=self.tmp.name, AGENT_CRED_BACKENDS="file")
        flags = ["-euo", "pipefail"] if strict else []
        return subprocess.run(["bash", *flags, "-c", script], env=env, capture_output=True, text=True)

    def test_lib_sh_exposes_the_neutral_namespace_and_runtime_dir_under_set_u(self):
        r = self.sh(f'source "{self.REPO}/lib/lib.sh"; echo "$_KEYCHAIN_PREFIX|$_SKILLS_RUNTIME_DIR"', strict=True)
        self.assertEqual(r.stdout.strip(), f"common.agents|{self.agent}")

    def test_store_read_delete_roundtrip_keeps_the_secret_off_the_command_line(self):
        r = self.sh(
            f'source "{self.REPO}/scripts/credentials/_store.sh"\n'
            "store_credential jira-x bob 'pa\"ss $HOME `id`'\n"
            'read_credential jira-x bob; echo; verify_credential jira-x bob; delete_credential jira-x bob; read_credential jira-x bob'
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('pa"ss', r.stdout)
        self.assertIn("`id`", r.stdout)
        data = json.loads((self.agent / "credentials.json").read_text())
        self.assertEqual(data, {})

    def test_the_old_namespace_is_still_readable_through_the_shell_face(self):
        (self.agent / "credentials.json").write_text(json.dumps({"agent-skills-setup:gemini:me": "legacy-key"}))
        r = self.sh(f'source "{self.REPO}/scripts/credentials/_store.sh"; read_credential gemini me')
        self.assertEqual(r.stdout.strip(), "legacy-key")

    def test_inline_form_resolves_through_the_stable_symlink_path(self):
        r = self.sh(f'source "{self.REPO}/scripts/credentials/_store.sh"; read_credential_inline gemini me')
        self.assertIn("/bin/agent-cred", r.stdout)
        self.assertNotIn(str(self.REPO), r.stdout)


class TestShellFaceErrors(Base):
    REPO = CRED_DIR.parent.parent

    def sh(self, script, backends):
        import subprocess
        env = dict(os.environ, HOME=self.tmp.name, AGENT_CRED_BACKENDS=backends)
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)

    def test_delete_and_list_fail_loudly_on_a_locked_keychain(self):
        os.environ["FAKE_LOCKED"] = "1"
        src = f'source "{self.REPO}/scripts/credentials/_store.sh"'
        r = self.sh(f"{src}; delete_credential x y; echo rc=$?", "keychain")
        self.assertIn("rc=1", r.stdout)
        self.assertNotIn("(not found)", r.stdout)
        self.assertIn("delete failed", r.stderr)
        os.environ.pop("FAKE_LOCKED")
        os.environ["FAKE_DUMP_FAIL"] = "1"
        r = self.sh(f"{src}; list_credentials; echo rc=$?", "keychain")
        self.assertIn("rc=1", r.stdout)
        self.assertNotIn("(none)", r.stdout)


if __name__ == "__main__":
    unittest.main()
