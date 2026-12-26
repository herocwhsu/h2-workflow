#!/usr/bin/env python3
"""Per-repo settings for the shared hooks: the `hooks` block of <repo>/agent-harness.json.

  hookcfg.py get        <name> <repo>   shell assignments (H_*) for the hook
  hookcfg.py match [-z] <name> <repo>   stdin: repo-relative paths (NUL-separated with -z); stdout: those the hook covers
  hookcfg.py verify-cmds <repo>         the commands verify-gate runs
  hookcfg.py base <repo>                the commit the turn is measured against (empty: none)
  hookcfg.py show <repo> <path>         <path> as of that commit (exit 1 if absent there)

Names: checkov, placeholder, verify, secretScan. A hook other than secretScan runs only when its
block exists (opt-in); `"enabled": false` turns it off. An unknown key, a wrong type or a path
outside the repo exits 2 with the reason, so a typo cannot silently disable a gate.

The file belongs to the repo and the agent can edit it mid-turn, so what applies is the file as of the
merge-base (upstream, else origin/HEAD, else HEAD): a turn cannot weaken its own gate by deleting it,
editing it or committing a change, and a change takes effect once it is pushed. A working copy that
differs gets a note. Only a repo with no commit at all reads the working copy.
"""
import json
import os
import pathlib
import shlex
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pathglob  # noqa: E402

SCHEMA_VERSION = 1
YAML_GLOBS = ["**/*.yaml", "**/*.yml"]
DEFAULT_SKIP = ["CKV_K8S_8", "CKV_K8S_9", "CKV_K8S_10", "CKV_K8S_28"]
MAX_DEADLINE = 3000

SPEC = {
    "checkov": {"dir": "path", "baseline": "path", "include": "globs", "exclude": "globs",
                "skipChecks": "checks"},
    "placeholder": {"include": "globs", "exclude": "globs"},
    "verify": {"include": "globs", "exclude": "globs", "deadline": "int"},
    "secretScan": {"scope": ("worktree", "branch", "tree"), "osv": ("off", "npm", "recursive"),
                   "osvDir": "path"},
}


class ConfigError(Exception):
    pass


def git(repo: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def merge_base(repo: pathlib.Path) -> str:
    for ref in ("@{upstream}", "origin/HEAD"):
        mb = git(repo, "merge-base", ref, "HEAD")
        if mb.returncode == 0 and mb.stdout.strip():
            return mb.stdout.strip()
    head = git(repo, "rev-parse", "--verify", "-q", "HEAD")
    return head.stdout.strip() if head.returncode == 0 else ""


def parse(text: str, where: str):
    try:
        cfg = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"{where} is not valid JSON: {exc}")
    if not isinstance(cfg, dict):
        raise ConfigError(f"{where} is not a JSON object")
    return cfg


def hooks_of(cfg, where: str):
    block = (cfg or {}).get("hooks")
    if block is not None and not isinstance(block, dict):
        raise ConfigError(f"{where}: hooks must be an object")
    return block


def configs(repo: pathlib.Path):
    """(working copy or None, merge-base copy or None, merge-base commit)"""
    path = repo / "agent-harness.json"
    if path.is_symlink():
        raise ConfigError("agent-harness.json must not be a symlink")
    work = None
    if path.is_file():
        try:
            work = parse(path.read_text(encoding="utf-8"), "agent-harness.json")
        except OSError as exc:
            raise ConfigError(f"cannot read agent-harness.json: {exc}")
    base = merge_base(repo)
    old = None
    if base:
        ls = git(repo, "ls-tree", base, "--", "agent-harness.json")
        if ls.returncode != 0:
            raise ConfigError(
                f"failed to inspect agent-harness.json at the merge-base: {ls.stderr.strip() or ls.returncode}"
            )
        tree = ls.stdout.strip()
        if tree.startswith("120000"):
            raise ConfigError("agent-harness.json must not be a symlink")
        if tree:
            shown = git(repo, "show", f"{base}:agent-harness.json")
            if shown.returncode != 0:
                raise ConfigError(
                    f"failed to read agent-harness.json at the merge-base: {shown.stderr.strip() or shown.returncode}"
                )
            old = parse(shown.stdout, "agent-harness.json at the merge-base")
    return work, old, base


def load(repo: pathlib.Path):
    """(effective hooks block or None, note)"""
    work, old, base = configs(repo)
    if not base:
        return hooks_of(work, "agent-harness.json"), ""
    block = hooks_of(old, "agent-harness.json at the merge-base")
    if hooks_of(work, "agent-harness.json") != block:
        return block, "agent-harness.json hooks differ from the merge-base; using the merge-base version until the change is pushed"
    return block, ""


def verify_commands(repo: pathlib.Path) -> list:
    """The merge-base `verify` list plus commands the turn added: a turn can tighten, not loosen."""
    work, old, base = configs(repo)
    lists = []
    for cfg in ((old, work) if base else (work,)):
        value = (cfg or {}).get("verify", [])
        if not isinstance(value, list) or not all(isinstance(c, str) for c in value):
            raise ConfigError("verify must be a list of strings")
        lists.append(value)
    out = list(lists[0])
    out += [c for c in lists[-1] if c not in out]
    return out


def clean_path(value, where: str, repo: pathlib.Path) -> str:
    """A normalised repo-relative path that stays inside the repo and goes through no symlink."""
    if not isinstance(value, str) or not value.strip() or value.startswith(("/", "-")):
        raise ConfigError(f"{where} must be a repo-relative path")
    root = os.path.realpath(repo)
    lexical = os.path.normpath(os.path.join(root, value))
    if lexical != root and not lexical.startswith(root + os.sep):
        raise ConfigError(f"{where} {value!r} is outside the repo")
    if os.path.realpath(lexical) != lexical:
        raise ConfigError(f"{where} {value!r} goes through a symlink")
    return os.path.relpath(lexical, root)


def clean(name: str, raw, repo: pathlib.Path) -> dict:
    if not isinstance(raw, dict):
        raise ConfigError(f"hooks.{name} must be an object")
    allowed = dict(SPEC[name], enabled="bool")
    out = {}
    for key, value in raw.items():
        kind = allowed.get(key)
        if kind is None:
            raise ConfigError(f"hooks.{name}: unknown key {key!r} (allowed: {sorted(allowed)})")
        where = f"hooks.{name}.{key}"
        if kind == "bool":
            if not isinstance(value, bool):
                raise ConfigError(f"{where} must be true or false")
        elif kind == "int":
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_DEADLINE:
                raise ConfigError(f"{where} must be an integer from 1 to {MAX_DEADLINE} (seconds)")
        elif kind == "path":
            value = clean_path(value, where, repo)
        elif kind == "globs":
            try:
                value = pathglob.validate(value, where)
            except ValueError as exc:
                raise ConfigError(str(exc))
        elif kind == "checks":
            if not isinstance(value, list) or not all(
                isinstance(v, str) and v.replace("_", "").isalnum() for v in value
            ):
                raise ConfigError(f"{where} must be a list of check ids such as CKV_K8S_8")
        else:
            if value not in kind:
                raise ConfigError(f"{where} must be one of {list(kind)}")
        out[key] = value
    return out


def effective(name: str, repo: pathlib.Path):
    """(settings dict or None when the hook is not configured, note)"""
    if name not in SPEC:
        raise ConfigError(f"unknown hook {name!r}")
    block, note = load(repo)
    if block is not None:
        version = block.get("schema", SCHEMA_VERSION)
        if version != SCHEMA_VERSION:
            raise ConfigError(f"hooks.schema {version!r} is not supported here (this install reads {SCHEMA_VERSION}); update h2-workflow")
        for key in block:
            if key != "schema" and key not in SPEC:
                raise ConfigError(f"hooks: unknown hook {key!r} (known: {sorted(SPEC)})")
    raw = (block or {}).get(name)
    if raw is None:
        return (None if name != "secretScan" else {}), note
    return clean(name, raw, repo), note


def includes(name: str, cfg: dict) -> list:
    if "include" in cfg:
        return cfg["include"]
    if name == "verify":
        return ["**"]
    if name == "checkov":
        base = cfg.get("dir", ".").strip("/")
        return YAML_GLOBS if base in ("", ".") else [f"{base}/**/*.yaml", f"{base}/**/*.yml"]
    return YAML_GLOBS


def sh(name: str, value) -> str:
    return f"{name}={shlex.quote(str(value))}"


def cmd_get(name: str, repo: pathlib.Path) -> int:
    present, note = effective(name, repo)
    lines = [sh("H_NOTE", note), sh("H_PRESENT", 0 if present is None else 1)]
    cfg = present or {}
    lines.append(sh("H_ENABLED", 0 if present is None or present.get("enabled") is False else 1))
    rootdir = cfg.get("dir", ".")
    lines.append(sh("H_DIR", (repo / rootdir).resolve()))
    lines.append(sh("H_BASELINE", cfg.get("baseline") or os.path.normpath(os.path.join(rootdir, ".checkov.baseline"))))
    lines.append(sh("H_SKIP", ",".join(cfg.get("skipChecks", DEFAULT_SKIP))))
    lines.append(sh("H_DEADLINE", cfg.get("deadline", 0)))
    lines.append(sh("H_SCOPE", cfg.get("scope", "")))
    lines.append(sh("H_OSV", cfg.get("osv", "")))
    lines.append(sh("H_OSVDIR", (repo / cfg["osvDir"]).resolve() if "osvDir" in cfg else ""))
    print("\n".join(lines))
    return 0


def cmd_match(name: str, repo: pathlib.Path, nul: bool) -> int:
    cfg, _ = effective(name, repo)
    cfg = cfg or {}
    inc = [pathglob.compile_pattern(p) for p in includes(name, cfg)]
    exc = [pathglob.compile_pattern(p) for p in cfg.get("exclude", [])]
    data = sys.stdin.buffer.read().decode("utf-8", "surrogateescape")
    for line in data.split("\0" if nul else "\n"):
        if line and pathglob.matches(line, inc) and not (exc and pathglob.matches(line, exc)):
            sys.stdout.buffer.write(line.encode("utf-8", "surrogateescape") + b"\n")
    return 0


def main(argv: list) -> int:
    args = argv[1:]
    try:
        if args[:1] == ["get"] and len(args) == 3:
            return cmd_get(args[1], pathlib.Path(args[2]).resolve())
        if args[:1] == ["match"] and len(args) in (3, 4):
            nul = args[1] == "-z"
            rest = args[2:] if nul else args[1:]
            if len(rest) == 2:
                return cmd_match(rest[0], pathlib.Path(rest[1]).resolve(), nul)
        if args[:1] == ["verify-cmds"] and len(args) == 2:
            for cmd in verify_commands(pathlib.Path(args[1]).resolve()):
                print(cmd)
            return 0
        if args[:1] == ["base"] and len(args) == 2:
            print(merge_base(pathlib.Path(args[1]).resolve()))
            return 0
        if args[:1] == ["show"] and len(args) == 3:
            repo = pathlib.Path(args[1]).resolve()
            base = merge_base(repo)
            shown = subprocess.run(["git", "-C", str(repo), "show", f"{base}:{args[2]}"],
                                   capture_output=True) if base else None
            if shown is None or shown.returncode != 0:
                return 1
            sys.stdout.buffer.write(shown.stdout)
            return 0
    except ConfigError as exc:
        print(f"hookcfg: {exc}", file=sys.stderr)
        return 2
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
