#!/usr/bin/env bash
# secret-scan.sh — Stop hook: gitleaks secret scan (+ osv-scanner where npm lockfiles exist)
# Per-repo settings: agent-harness.json `hooks.secretScan` {scope, osv, osvDir, enabled}; an env var wins over it.
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! CFG=$(python3 "$HERE/hookcfg.py" get secretScan "$REPO_ROOT"); then
  echo "secret-scan: invalid hooks config in agent-harness.json (see above); the scan did not run" >&2
  exit 2
fi
eval "$CFG"
[[ -z "$H_NOTE" ]] || echo "  NOTE  $H_NOTE" >&2
if [[ "$H_ENABLED" != 1 ]]; then
  echo "  SKIP  secretScan disabled for this repo"
  exit 0
fi
# Default disables OSV dependency scans; a repo opts in with osv npm|recursive.
OSV_SCOPE="${OSV_SCOPE:-${H_OSV:-off}}"
OSV_NPM_SCAN_DIR="${OSV_NPM_SCAN_DIR:-${H_OSVDIR:-$REPO_ROOT}}"

# Scope modes (SECRET_SCAN_SCOPE or hooks.secretScan.scope):
#   worktree (default) — staged, unstaged, and untracked files only (zero cost on read-only turns
#                        even when the branch is ahead of upstream).
#   branch             — merge-base '@{upstream}'..HEAD plus untracked files.
#   tree               — full tracked + untracked tree.
SCAN_SCOPE="${SECRET_SCAN_SCOPE:-${H_SCOPE:-worktree}}"

# NUL-separated, unquoted: git C-quotes names with a quote, tab, newline or backslash, and such a
# file would then never be copied or scanned.
changed_list() {
  local base=HEAD
  if [[ "$SCAN_SCOPE" == branch ]]; then
    base=$(python3 "$HERE/hookcfg.py" base "$REPO_ROOT" 2>/dev/null) || base=""
    if ! git -C "$REPO_ROOT" rev-parse -q --verify '@{upstream}' >/dev/null 2>&1 \
      && ! git -C "$REPO_ROOT" rev-parse -q --verify origin/HEAD >/dev/null 2>&1; then
      echo "  NOTE  branch scope without an upstream is measured against HEAD: set an upstream" >&2
    fi
    [[ -n "$base" ]] || base=HEAD
  fi
  git -c core.quotePath=false -C "$REPO_ROOT" diff -z --name-only "$base" -- 2>/dev/null || true
  git -c core.quotePath=false -C "$REPO_ROOT" ls-files -z --others --exclude-standard 2>/dev/null || true
}

# Only review: an investigate run has full write access, so it can leave a secret behind.
if [[ "${OUTSIDE_AGENT_PURPOSE:-}" == review ]]; then
  echo "  SKIP  outside-agent review is read-only"
  exit 0
fi

CHANGED_LIST=$(mktemp)
SCAN_TMP=""
trap 'rm -f "$CHANGED_LIST"; [[ -z "$SCAN_TMP" ]] || rm -rf "$SCAN_TMP"' EXIT
if [[ "$SCAN_SCOPE" != tree ]]; then
  changed_list > "$CHANGED_LIST"
  if [[ ! -s "$CHANGED_LIST" ]]; then
    echo "  SKIP  turn changed nothing in scope"
    exit 0
  fi
fi


WARN=0

echo "=== Gitleaks secret scan ==="
if command -v gitleaks &>/dev/null; then
  # NB: gitleaks 8.x has no -q flag (an invalid flag exits 1 and read as a
  # permanent false "secrets found"); quiet via --no-banner + log-level.
  # Scans a copy of only the files git would commit: --no-git over the repo also
  # walks ignored build output (Handy's 11 GB target/ took 151 s and warned on
  # .rmeta files), and gitleaks has no gitignore option. `--source .` inside the
  # copy, not an absolute path: gitleaks bakes --source into each finding's
  # fingerprint, so an absolute one can never match a .gitleaksignore entry
  # committed as file:rule:line.
  # No failure here may end the hook under set -e before gitleaks runs (a Stop
  # exit 1 does not block): without a temp folder the whole tree is scanned in
  # place as before; a file tar cannot read (mode 000, vanished mid-copy) is
  # skipped, the rest is scanned, and the gap blocks the turn.
  SCAN_DIR="$REPO_ROOT"
  if SCAN_TMP=$(mktemp -d) && mkdir "$SCAN_TMP/tree"; then
    SCAN_DIR="$SCAN_TMP/tree"
    if [[ "$SCAN_SCOPE" == worktree ]]; then
      if ! while IFS= read -r -d '' f; do
            if [[ -f "$REPO_ROOT/$f" && ! -L "$REPO_ROOT/$f" && "$f" != .gitleaks.toml && "$f" != .gitleaksignore ]]; then printf '%s\0' "$f"; fi
          done < "$CHANGED_LIST" \
        | tar -C "$REPO_ROOT" --null -T - -cf - 2>"$SCAN_TMP/copy.err" \
        | tar -xf - -C "$SCAN_DIR" 2>>"$SCAN_TMP/copy.err"; then
        echo "WARNING: some files were not scanned — they could not be copied:" >&2
        head -10 "$SCAN_TMP/copy.err" >&2 || true
        WARN=1
      fi
    else
      if ! git -C "$REPO_ROOT" ls-files -z --cached --others --exclude-standard \
        | while IFS= read -r -d '' f; do
            if [[ -f "$REPO_ROOT/$f" && ! -L "$REPO_ROOT/$f" && "$f" != .gitleaks.toml && "$f" != .gitleaksignore ]]; then printf '%s\0' "$f"; fi
          done \
        | tar -C "$REPO_ROOT" --null -T - -cf - 2>"$SCAN_TMP/copy.err" \
        | tar -xf - -C "$SCAN_DIR" 2>>"$SCAN_TMP/copy.err"; then
        echo "WARNING: some files were not scanned — they could not be copied:" >&2
        head -10 "$SCAN_TMP/copy.err" >&2 || true
        WARN=1
      fi
    fi
  else
    echo "  NOTE  no temp folder for the commit-scope copy; scanning the whole tree"
  fi
  # (Both files are left out of the copy: gitleaks would otherwise pick up the working-tree ones itself.)
  # The ignore list and the config are read as of the merge-base: a turn that could write its own
  # .gitleaksignore or .gitleaks.toml could silence its own findings.
  GL_OPTS=()
  GL_CFG=$(mktemp -d)
  trap 'rm -f "$CHANGED_LIST"; rm -rf "$GL_CFG"; [[ -z "$SCAN_TMP" ]] || rm -rf "$SCAN_TMP"' EXIT
  if python3 "$HERE/hookcfg.py" show "$REPO_ROOT" .gitleaksignore > "$GL_CFG/ignore" 2>/dev/null; then
    GL_OPTS+=(-i "$GL_CFG/ignore")
  fi
  if [[ -z "${GITLEAKS_CONFIG:-}${GITLEAKS_CONFIG_TOML:-}" ]] \
    && python3 "$HERE/hookcfg.py" show "$REPO_ROOT" .gitleaks.toml > "$GL_CFG/config.toml" 2>/dev/null; then
    GL_OPTS+=(-c "$GL_CFG/config.toml")
  fi
  if ! out=$(cd "$SCAN_DIR" && gitleaks detect --source . --no-git --redact --no-banner --log-level error "${GL_OPTS[@]+"${GL_OPTS[@]}"}" 2>&1); then
    echo "WARNING: gitleaks found potential secrets — review before committing" >&2
    echo "$out" | head -30 >&2
    WARN=1
  else
    echo "  OK  gitleaks"
  fi
else
  echo "  SKIP  gitleaks not installed"
fi

if [[ "$OSV_SCOPE" == recursive ]]; then
  # OSV_SCOPE=recursive (env): every manifest osv knows, Python ones included, for
  # a repo with no py-guard to run pip-audit.
  echo ""
  echo "=== OSV dependency scan ==="
  if ! command -v osv-scanner &>/dev/null; then
    echo "  SKIP  osv-scanner not installed"
  elif out=$(cd "$REPO_ROOT" && osv-scanner scan source --recursive . --verbosity error 2>&1); then
    echo "  OK  osv-scanner"
  elif [[ "$out" == *"No package sources found"* ]]; then
    # osv exits non-zero for "nothing to scan" as for findings.
    echo "  OK  osv-scanner (no scannable dependency manifests found)"
  else
    echo "WARNING: osv-scanner found vulnerable dependencies" >&2
    echo "$out" | tail -30 >&2
    WARN=1
  fi
elif [[ "$OSV_SCOPE" == npm && -n "$OSV_NPM_SCAN_DIR" ]]; then
  echo ""
  echo "=== OSV dependency scan ==="
  if command -v osv-scanner &>/dev/null; then
    # osv-scanner v2 syntax; no -q flag. Scoped to npm lockfiles only: on
    # requirements.txt osv RESOLVES transitive deps at their minimum versions
    # and reports phantom ancient CVEs — pip-audit in py-guard owns Python.
    LOCKFILES=()
    while IFS= read -r lf; do LOCKFILES+=(-L "$lf"); done \
      < <(find "$OSV_NPM_SCAN_DIR" -maxdepth 2 -name package-lock.json 2>/dev/null)
    if [[ ${#LOCKFILES[@]} -eq 0 ]]; then
      echo "  SKIP  no npm lockfiles found"
    elif ! out=$(osv-scanner scan source "${LOCKFILES[@]}" 2>&1); then
      echo "WARNING: osv-scanner found vulnerable dependencies" >&2
      echo "$out" | tail -30 >&2
      WARN=1
    else
      echo "  OK  osv-scanner"
    fi
  else
    echo "  SKIP  osv-scanner not installed"
  fi
fi

[[ $WARN -eq 0 ]] && exit 0 || exit 2
