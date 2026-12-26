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
HARNESS_TMP=""
cleanup_harness() {
  if [[ -n "$HARNESS_TMP" ]]; then
    rm -f "$HARNESS_TMP"
  fi
}
trap cleanup_harness EXIT

if [[ -L "$HARNESS_FILE" ]]; then
  echo "semgrep-runner: agent-harness.json must not be a symlink" >&2
  exit 2
fi

base_rc=0
HARNESS_BASE="$(python3 "$HERE/hookcfg.py" base "$REPO_ROOT" 2>/dev/null)" || base_rc=$?
if [[ "$base_rc" -ne 0 ]]; then
  echo "semgrep-runner: failed to resolve git merge-base via hookcfg.py (rc=$base_rc)" >&2
  exit 2
fi
if [[ -n "$HARNESS_BASE" ]]; then
  ls_rc=0
  tree_entry="$(git -C "$REPO_ROOT" ls-tree "$HARNESS_BASE" -- agent-harness.json 2>/dev/null)" || ls_rc=$?
  if [[ "$ls_rc" -ne 0 ]]; then
    echo "semgrep-runner: failed to inspect agent-harness.json at merge-base (rc=$ls_rc)" >&2
    exit 2
  fi
  if [[ "$tree_entry" == 120000* ]]; then
    echo "semgrep-runner: agent-harness.json must not be a symlink" >&2
    exit 2
  fi
  if [[ -z "$tree_entry" ]]; then
    if [[ ! -f "$HARNESS_FILE" ]]; then
      echo "  SKIP  no agent-harness.json in $REPO_ROOT"
      exit 0
    fi
  else
    BASE_HARNESS_TMP="$(mktemp)"
    rc=0
    python3 "$HERE/hookcfg.py" show "$REPO_ROOT" agent-harness.json > "$BASE_HARNESS_TMP" 2>/dev/null || rc=$?
    if [[ "$rc" -eq 0 ]]; then
      HARNESS_FILE="$BASE_HARNESS_TMP"
      HARNESS_TMP="$BASE_HARNESS_TMP"
    else
      rm -f "$BASE_HARNESS_TMP"
      echo "semgrep-runner: failed to read agent-harness.json at merge-base (rc=$rc)" >&2
      exit 2
    fi
  fi
else
  if [[ ! -f "$HARNESS_FILE" ]]; then
    echo "  SKIP  no agent-harness.json in $REPO_ROOT"
    exit 0
  fi
fi

python3 - "$HARNESS_FILE" "$TEMPLATES_DIR" "$REPO_ROOT" "$DRY_RUN" "$SCAN_ALL" "$HERE" <<'PY'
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

sys.path.insert(0, sys.argv[6])
import pathglob  # noqa: E402
from pathglob import compile_pattern, matches  # noqa: E402


def path_patterns(key: str) -> list[str]:
    if sg.get(key) is None:
        return []
    try:
        return pathglob.validate(sg[key], key)
    except ValueError as exc:
        fail(str(exc))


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
