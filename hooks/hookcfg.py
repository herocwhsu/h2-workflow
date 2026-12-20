#!/usr/bin/env python3
"""Per-repo settings for the shared hooks: the `hooks` block of <repo>/agent-harness.json.

  hookcfg.py get   <name> <repo>   shell assignments (H_*) for the hook
  hookcfg.py match <name> <repo>   stdin: repo-relative paths; stdout: those the hook covers

Names: checkov, placeholder, verify, secretScan. A hook other than secretScan runs only when its
block exists (opt-in); `"enabled": false` turns it off. An unknown key, a wrong type or a path
outside the repo exits 2 with the reason, so a typo cannot silently disable a gate.

The file belongs to the repo and the agent can edit it mid-turn. When its `hooks` block differs from
the one at the merge-base (same chain as semgrep-runner), the merge-base block is used and a note
says so: a turn cannot weaken its own gate, and a change takes effect once it is committed and pushed.
"""
import json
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


def hooks_block(text: str, where: str):
    try:
        cfg = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"{where} is not valid JSON: {exc}")
    block = cfg.get("hooks") if isinstance(cfg, dict) else None
    if block is not None and not isinstance(block, dict):
        raise ConfigError(f"{where}: hooks must be an object")
    return block


def load(repo: pathlib.Path):
    """(effective hooks block or None, note)"""
    path = repo / "agent-harness.json"
    if not path.is_file():
        return None, ""
    try:
        work = hooks_block(path.read_text(encoding="utf-8"), "agent-harness.json")
    except OSError as exc:
        raise ConfigError(f"cannot read agent-harness.json: {exc}")
    base = merge_base(repo)
    if base:
        shown = git(repo, "show", f"{base}:agent-harness.json")
        if shown.returncode == 0:
            try:
                old = hooks_block(shown.stdout, "agent-harness.json at the merge-base")
            except ConfigError:
                old = None
            if old is not None and old != work:
                return old, "hooks config changed in this turn; using the merge-base version until it is pushed"
    return work, ""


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
            if not isinstance(value, str) or not value.strip() or value.startswith(("/", "-")):
                raise ConfigError(f"{where} must be a repo-relative path")
            target = (repo / value).resolve()
            if not target.is_relative_to(repo.resolve()):
                raise ConfigError(f"{where} {value!r} is outside the repo")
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
    lines.append(sh("H_BASELINE", (repo / cfg.get("baseline", f"{rootdir}/.checkov.baseline")).resolve()))
    lines.append(sh("H_SKIP", ",".join(cfg.get("skipChecks", DEFAULT_SKIP))))
    lines.append(sh("H_DEADLINE", cfg.get("deadline", 0)))
    lines.append(sh("H_SCOPE", cfg.get("scope", "")))
    lines.append(sh("H_OSV", cfg.get("osv", "")))
    lines.append(sh("H_OSVDIR", (repo / cfg["osvDir"]).resolve() if "osvDir" in cfg else ""))
    print("\n".join(lines))
    return 0


def cmd_match(name: str, repo: pathlib.Path) -> int:
    cfg, _ = effective(name, repo)
    cfg = cfg or {}
    inc = [pathglob.compile_pattern(p) for p in includes(name, cfg)]
    exc = [pathglob.compile_pattern(p) for p in cfg.get("exclude", [])]
    for line in sys.stdin.read().splitlines():
        if line and pathglob.matches(line, inc) and not (exc and pathglob.matches(line, exc)):
            print(line)
    return 0


def main(argv: list) -> int:
    if len(argv) != 4 or argv[1] not in ("get", "match"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        repo = pathlib.Path(argv[3]).resolve()
        return (cmd_get if argv[1] == "get" else cmd_match)(argv[2], repo)
    except ConfigError as exc:
        print(f"hookcfg: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
