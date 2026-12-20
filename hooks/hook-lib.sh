# shellcheck shell=bash
# hook-lib.sh — sourced by the shared hooks. Needs REPO_ROOT.
# load_cfg <name>: sets H_* from the repo's agent-harness.json `hooks.<name>` block (see hookcfg.py);
# exits 2 on an invalid block and 0 (SKIP) when the hook is not configured or disabled.
HOOK_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

load_cfg() {
  local out
  if ! out=$(python3 "$HOOK_LIB_DIR/hookcfg.py" get "$1" "$REPO_ROOT"); then
    echo "$1: invalid hooks config in agent-harness.json (see above); fix it, the check did not run" >&2
    exit 2
  fi
  eval "$out"
  [[ -n "$H_NOTE" ]] && echo "  NOTE  $H_NOTE" >&2
  if [[ "$H_PRESENT" != 1 || "$H_ENABLED" != 1 ]]; then
    echo "  SKIP  $1 not configured for this repo"
    exit 0
  fi
}

# changed_paths <name>: files the turn changed that hooks.<name> covers. Measured against the
# merge-base with upstream, NOT HEAD: gating on uncommitted changes alone lets a session commit a
# broken tree, stop, and skip every check. No upstream falls back to HEAD.
changed_paths() {
  local base
  base=$(git -C "$REPO_ROOT" merge-base '@{upstream}' HEAD 2>/dev/null || echo HEAD)
  {
    git -C "$REPO_ROOT" diff --name-only "$base" 2>/dev/null || true
    git -C "$REPO_ROOT" ls-files --others --exclude-standard 2>/dev/null || true
  } | sort -u | python3 "$HOOK_LIB_DIR/hookcfg.py" match "$1" "$REPO_ROOT"
}
