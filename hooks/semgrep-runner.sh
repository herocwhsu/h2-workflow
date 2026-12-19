#!/usr/bin/env bash
# semgrep-runner.sh — Repo-local Semgrep runner driven by <repo>/agent-harness.json.
# Never runs multi-language scans: only loads templates declared in `semgrep.extends`
# and only scans changed files whose extensions match the repo's declared stack
# (and, when `semgrep.include` lists globs, whose path matches one of them).
#
# Usage: bash semgrep-runner.sh [--dry-run] [--all] [repo_dir]
set -euo pipefail

DRY_RUN=0
SCAN_ALL=0
REPO_ARG=""
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --all) SCAN_ALL=1 ;;
    *) REPO_ARG="$arg" ;;
  esac
done

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATES_DIR="$(cd "$HERE/../templates/semgrep" && pwd)"
REPO_ROOT="$(git -C "${REPO_ARG:-$PWD}" rev-parse --show-toplevel 2>/dev/null || (cd "${REPO_ARG:-$PWD}" && pwd))"
HARNESS_FILE="$REPO_ROOT/agent-harness.json"

if [[ ! -f "$HARNESS_FILE" ]]; then
  echo "  SKIP  no agent-harness.json in $REPO_ROOT"
  exit 0
fi

python3 - "$HARNESS_FILE" "$TEMPLATES_DIR" "$REPO_ROOT" "$DRY_RUN" "$SCAN_ALL" <<'PY'
import json, pathlib, re, shutil, subprocess, sys

harness_path = pathlib.Path(sys.argv[1])
templates_dir = pathlib.Path(sys.argv[2])
repo_root = pathlib.Path(sys.argv[3]).resolve()
dry_run = sys.argv[4] == "1"
scan_all = sys.argv[5] == "1"

EXT_BY_STACK = {
    "python": {".py"},
    "go": {".go"},
    "ts": {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue"},
    "rust": {".rs"},
    "shell": {".sh", ".bash"},
    "yaml": {".yml", ".yaml"},
}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$")
# agent-harness.json comes from the repo, which may be untrusted: only flags that
# neither write files nor widen the scan, each with exactly one value.
ALLOWED_ARGS = {"--severity", "--exclude-rule", "--timeout", "--max-target-bytes"}
SEMGREP_TIMEOUT_S = 80


def fail(msg: str) -> None:
    print(f"semgrep-runner: {msg}", file=sys.stderr)
    sys.exit(2)


def str_list(container: dict, key: str) -> list[str]:
    value = container.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        fail(f"{key} must be a list of strings")
    return [v.strip() for v in value if v.strip()]


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True)


try:
    cfg = json.loads(harness_path.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError) as exc:
    fail(f"invalid {harness_path}: {exc}")

sg = cfg.get("semgrep")
if not isinstance(sg, dict) or sg.get("enabled") is False:
    print("  SKIP  semgrep not configured in agent-harness.json")
    sys.exit(0)

stacks = [s.lower() for s in str_list(cfg, "stack")]
if "extends" in sg and sg["extends"] is not None:
    extends = [e.lower() for e in str_list(sg, "extends")]
else:
    extends = [s for s in stacks if NAME_RE.match(s) and (templates_dir / f"{s}.yml").is_file()]

configs: list[str] = []
for name in extends:
    tpl = templates_dir / f"{name}.yml"
    if not NAME_RE.match(name) or not tpl.is_file():
        fail(f"unknown template {name!r} ({tpl})")
    configs.append(str(tpl))

extra = sg.get("extraConfig")
if extra is not None:
    if not isinstance(extra, str) or not extra.strip():
        fail("extraConfig must be a repo-relative path")
    extra_path = (repo_root / extra.strip()).resolve()
    if not extra_path.is_relative_to(repo_root):
        fail(f"extraConfig {extra!r} is outside the repo")
    if extra_path.is_file():
        configs.append(str(extra_path))

for rs in str_list(sg, "rulesets"):
    kind, _, rest = rs.partition("/")
    segments = rest.split("/") if rest else []
    if kind not in ("p", "r") or not segments or not all(SEGMENT_RE.match(x) for x in segments):
        fail(f"invalid ruleset {rs!r} (want p/<name> or r/<id>)")
    configs.append(rs)

MAX_PATTERNS = 50
MAX_PATTERN_LEN = 200


def path_patterns(key: str) -> list[str]:
    """Repo-relative globs in the subset where this runner and semgrep's gitignore-style
    --include/--exclude agree: `*`, `?`, `**` as a whole segment, a trailing `/`.
    Anything else fails loudly rather than scanning a different set in one mode."""
    raw = sg.get(key)
    if raw is not None and (not isinstance(raw, list) or not all(isinstance(v, str) and v.strip() for v in raw)):
        fail(f"{key} must be a list of non-empty strings")
    pats = str_list(sg, key)
    if len(pats) > MAX_PATTERNS:
        fail(f"{key} has more than {MAX_PATTERNS} patterns")
    for pat in pats:
        body = pat.rstrip("/")
        segments = body.split("/")
        if (
            len(pat) > MAX_PATTERN_LEN
            or not body
            or pat.startswith(("/", "-", "!", "#", "./"))
            or any(ord(c) < 0x20 or ord(c) == 0x7F or c in "[]{}\\" for c in pat)
            or ".." in segments
            or "" in segments
            or any("**" in seg and seg != "**" for seg in segments)
        ):
            fail(f"invalid {key} pattern {pat!r} (want a repo-relative glob: *, ?, ** as a whole segment)")
    return pats


def segment_match(pat: str, name: str) -> bool:
    """`*` and `?` within one path segment; greedy with one backtrack point, so no blowup."""
    p = n = 0
    star, mark = -1, 0
    while n < len(name):
        if p < len(pat) and pat[p] in ("?", name[n]):
            p, n = p + 1, n + 1
        elif p < len(pat) and pat[p] == "*":
            star, mark, p = p, n, p + 1
        elif star >= 0:
            mark += 1
            p, n = star + 1, mark
        else:
            return False
    while p < len(pat) and pat[p] == "*":
        p += 1
    return p == len(pat)


def segments_match(pats: list[str], parts: list[str]) -> bool:
    """`**` spans zero or more segments (one or more when last); a table, not backtracking."""
    np_, ns = len(pats), len(parts)
    ok = [[False] * (ns + 1) for _ in range(np_ + 1)]
    ok[np_][ns] = True
    for i in range(np_ - 1, -1, -1):
        for j in range(ns, -1, -1):
            if pats[i] == "**":
                ok[i][j] = (j < ns and (ok[i][j + 1] or ok[i + 1][j + 1])) if i == np_ - 1 else (
                    ok[i + 1][j] or (j < ns and ok[i][j + 1]))
            else:
                ok[i][j] = j < ns and ok[i + 1][j + 1] and segment_match(pats[i], parts[j])
    return ok[0][0]


def compile_pattern(pat: str) -> tuple[list[str], bool, bool]:
    """(segments, anchored, directory-only). gitignore-style: no `/` inside matches at any depth."""
    body = pat.rstrip("/")
    segs: list[str] = []
    for seg in body.split("/"):
        if not (seg == "**" and segs and segs[-1] == "**"):
            segs.append(seg)
    dir_only = pat.endswith("/")
    if dir_only and len(segs) > 1 and segs[-1] == "**":
        segs.pop()  # `src/**/` names src and every directory below it, as `src/` does
    return segs, "/" in body, dir_only


def matches(rel: str, compiled: list[tuple[list[str], bool, bool]]) -> bool:
    """A pattern matching a parent directory covers everything below it; `x/` matches directories only."""
    parts = rel.split("/")
    for segs, anchored, dir_only in compiled:
        depth = len(parts) - 1 if dir_only else len(parts)
        if anchored:
            if any(segments_match(segs, parts[:k]) for k in range(1, depth + 1)):
                return True
        elif any(segment_match(segs[0], part) for part in parts[:depth]):
            return True
    return False


excludes = path_patterns("exclude")
includes = path_patterns("include")
exclude_res = [compile_pattern(x) for x in excludes]
include_res = [compile_pattern(x) for x in includes]
extra_args = str_list(sg, "args")
if len(extra_args) % 2 or any(
    extra_args[i] not in ALLOWED_ARGS or extra_args[i + 1].startswith("-")
    for i in range(0, len(extra_args), 2)
):
    fail(f"invalid args {extra_args!r} (allowed, each with one value: {sorted(ALLOWED_ARGS)})")

if not configs:
    print("  SKIP  no semgrep configs resolved")
    sys.exit(0)

allowed_exts: set[str] = set()
for s in (stacks or extends):
    allowed_exts |= EXT_BY_STACK.get(s, set())

# Merge-base with upstream (else origin/HEAD, for a branch not pushed yet), not
# HEAD: scoping to uncommitted changes lets a session commit a finding, stop, and
# skip the scan. Also the baseline, so findings already pushed don't block.
baseline = ""
for ref in ("@{upstream}", "origin/HEAD"):
    mb = git("merge-base", ref, "HEAD")
    if mb.returncode == 0 and mb.stdout.strip():
        baseline = mb.stdout.strip()
        break
else:
    head = git("rev-parse", "--verify", "-q", "HEAD")
    baseline = head.stdout.strip() if head.returncode == 0 else ""

targets: list[str] = []
if scan_all:
    targets = ["."]
else:
    if baseline:
        listed = git("diff", "-z", "--name-only", baseline).stdout + git(
            "ls-files", "-z", "--others", "--exclude-standard").stdout
    else:
        listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard").stdout
    for rel in sorted({x for x in listed.split("\0") if x}):
        p = repo_root / rel
        if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(repo_root):
            continue
        if allowed_exts and p.suffix.lower() not in allowed_exts:
            continue
        # semgrep ignores --include/--exclude for files named as targets, so filter here.
        if include_res and not matches(rel, include_res):
            continue
        if exclude_res and matches(rel, exclude_res):
            continue
        targets.append(rel)

if not targets:
    print("  SKIP  no changed files matching declared stack and include")
    sys.exit(0)

cmd = ["semgrep", "scan", "--error", "--quiet"]
if baseline and not scan_all:
    cmd += ["--baseline-commit", baseline]
for c in configs:
    cmd += ["--config", c]
for ex in excludes:
    cmd += ["--exclude", ex]
if scan_all:
    for inc in includes:
        cmd += ["--include", inc]
cmd += extra_args
cmd += ["--", *targets]

if dry_run:
    print(json.dumps({"cmd": cmd, "configs": configs, "targets": targets, "baseline": baseline}))
    sys.exit(0)

if not shutil.which("semgrep"):
    print("  SKIP  semgrep not installed")
    sys.exit(0)

# Exit 2 blocks the turn and only stderr reaches the model, so findings go there.
# A semgrep failure (offline registry, bad config, timeout) exits 1: shown, not
# blocking, so an outage cannot wedge every turn.
try:
    res = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, timeout=SEMGREP_TIMEOUT_S)
except subprocess.TimeoutExpired:
    print(f"semgrep failed: timed out after {SEMGREP_TIMEOUT_S}s", file=sys.stderr)
    sys.exit(1)
output = "\n".join((res.stdout + res.stderr).splitlines()[:60])
if res.returncode == 1:
    print("semgrep findings:", file=sys.stderr)
    print(output, file=sys.stderr)
    sys.exit(2)
if res.returncode != 0:
    print(f"semgrep failed (rc={res.returncode}); rerun without --quiet for detail:", file=sys.stderr)
    print(output, file=sys.stderr)
    sys.exit(1)
print("  OK  semgrep")
PY
