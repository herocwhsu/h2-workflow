#!/usr/bin/env bash
# semgrep-runner.sh — Repo-local Semgrep runner driven by <repo>/agent-harness.json.
# Never runs multi-language scans: only loads templates declared in `semgrep.extends`
# and only scans changed files whose extensions match the repo's declared stack.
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
import json, pathlib, shutil, subprocess, sys

harness_path = pathlib.Path(sys.argv[1])
templates_dir = pathlib.Path(sys.argv[2])
repo_root = pathlib.Path(sys.argv[3])
dry_run = sys.argv[4] == "1"
scan_all = sys.argv[5] == "1"

EXT_BY_STACK = {
    "python": {".py"},
    "go": {".go"},
    "ts": {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue"},
    "rust": {".rs"},
}

try:
    cfg = json.loads(harness_path.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError) as exc:
    print(f"semgrep-runner: invalid {harness_path}: {exc}", file=sys.stderr)
    sys.exit(2)

sg = cfg.get("semgrep")
if not isinstance(sg, dict) or sg.get("enabled") is False:
    print("  SKIP  semgrep not configured in agent-harness.json")
    sys.exit(0)

stacks = [str(s).strip().lower() for s in (cfg.get("stack") or []) if str(s).strip()]
extends = [str(e).strip().lower() for e in (sg.get("extends") or stacks) if str(e).strip()]

configs: list[str] = []
for name in extends:
    tpl = templates_dir / f"{name}.yml"
    if tpl.is_file():
        configs.append(str(tpl))
    else:
        print(f"semgrep-runner: unknown template {name!r} ({tpl})", file=sys.stderr)
        sys.exit(2)

extra = sg.get("extraConfig")
if isinstance(extra, str) and extra.strip():
    extra_path = (repo_root / extra.strip()).resolve()
    if extra_path.is_file():
        configs.append(str(extra_path))

if not configs:
    print("  SKIP  no semgrep configs resolved")
    sys.exit(0)

allowed_exts: set[str] = set()
for s in (stacks or extends):
    allowed_exts |= EXT_BY_STACK.get(s, set())

targets: list[str] = []
if scan_all:
    targets = ["."]
else:
    diff = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--name-only", "HEAD"],
        capture_output=True, text=True,
    )
    untracked = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard"],
        capture_output=True, text=True,
    )
    candidates = sorted({
        line.strip()
        for line in (diff.stdout + "\n" + untracked.stdout).splitlines()
        if line.strip()
    })
    for rel in candidates:
        p = repo_root / rel
        if not p.is_file():
            continue
        if allowed_exts and p.suffix.lower() not in allowed_exts:
            continue
        targets.append(rel)

if not targets:
    print("  SKIP  no changed files matching declared stack")
    sys.exit(0)

cmd = ["semgrep", "scan", "--error", "--quiet"]
for c in configs:
    cmd += ["--config", c]
for ex in sg.get("exclude") or []:
    if isinstance(ex, str) and ex.strip():
        cmd += ["--exclude", ex.strip()]
for extra_arg in sg.get("args") or []:
    if isinstance(extra_arg, str) and extra_arg.strip():
        cmd.append(extra_arg.strip())
cmd += targets

if dry_run:
    print(json.dumps({"cmd": cmd, "configs": configs, "targets": targets}))
    sys.exit(0)

if not shutil.which("semgrep"):
    print("  SKIP  semgrep not installed")
    sys.exit(0)

res = subprocess.run(cmd, cwd=repo_root)
sys.exit(2 if res.returncode != 0 else 0)
PY
