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
# merge-base (hookcfg.py base), NOT HEAD: gating on uncommitted changes alone lets a session commit
# a broken tree, stop, and skip every check. NUL-separated all the way, so odd file names count.
changed_paths() {
  set -o pipefail
  local base
  base=$(python3 "$HOOK_LIB_DIR/hookcfg.py" base "$REPO_ROOT") || return 1
  if [[ -n "$base" ]]; then
    {
      git -c core.quotePath=false -C "$REPO_ROOT" diff -z --name-only "$base" -- &&
      git -c core.quotePath=false -C "$REPO_ROOT" ls-files -z --others --exclude-standard
    } | python3 "$HOOK_LIB_DIR/hookcfg.py" match -z "$1" "$REPO_ROOT"
  else
    git -c core.quotePath=false -C "$REPO_ROOT" ls-files -z --cached --others --exclude-standard \
      | python3 "$HOOK_LIB_DIR/hookcfg.py" match -z "$1" "$REPO_ROOT"
  fi
}

# scoped_paths <name>: SCOPED = changed_paths; a failure to list them blocks instead of reading as "nothing changed".
# shellcheck disable=SC2034  # SCOPED is read by the hook that sources this
scoped_paths() {
  SCOPED=$(changed_paths "$1") || {
    echo "$1: could not list this turn's changes; the check did not run" >&2
    exit 2
  }
}
