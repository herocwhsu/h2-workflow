#!/usr/bin/env bash
# placeholder-guard.sh — PostToolUse: warn when an edit ADDS hardcoded IPs/credentials to YAML.
# Diff-aware: only lines this change introduces are checked, so committed values don't fire on every edit.
# Opt-in per repo: agent-harness.json `hooks.placeholder` {include, exclude}.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

input=$(cat)
parsed=$(printf '%s' "$input" | python3 -c "
import json,sys
d=json.load(sys.stdin)
i=d.get('tool_input',{})
f=i.get('path') or i.get('file_path') or ''
b=d.get('diff_base') or ''
print(f)
print(b)
" 2>/dev/null) || parsed=""
file=$(printf '%s\n' "$parsed" | sed -n '1p')
diff_base=$(printf '%s\n' "$parsed" | sed -n '2p')

[[ -z "$file" || ! -f "$file" ]] && exit 0
[[ "$file" != *.yaml && "$file" != *.yml ]] && exit 0
REPO_ROOT="$(git -C "$(dirname "$file")" rev-parse --show-toplevel 2>/dev/null)" || exit 0
# shellcheck source=hook-lib.sh
source "$here/hook-lib.sh"
load_cfg placeholder
abs="$(cd "$(dirname "$file")" && pwd -P)/$(basename "$file")"
rel="${abs#"$(cd "$REPO_ROOT" && pwd -P)"/}"
[[ -n "$(printf '%s\n' "$rel" | python3 "$here/hookcfg.py" match placeholder "$REPO_ROOT")" ]] || exit 0

cd "$REPO_ROOT"
if [[ -n "$diff_base" ]]; then
  if [[ "$diff_base" == "__UNBORN__" ]]; then
    added=$(cat -- "$rel")
  elif [[ "$diff_base" =~ ^[0-9a-fA-F]{40,64}$ ]] && git rev-parse --verify -q "${diff_base}^{commit}" >/dev/null 2>&1; then
    if git ls-files --error-unmatch -- "$rel" &>/dev/null; then
      added=$(git diff -U0 "$diff_base" -- "$rel" 2>/dev/null | grep '^+[^+]' | cut -c2- || true)
    else
      added=$(cat -- "$rel")
    fi
  else
    # Fail closed if the recorded base commit is invalid/unreachable.
    added=$(cat -- "$rel")
  fi
elif git ls-files --error-unmatch -- "$rel" &>/dev/null; then
  added=$(git diff -U0 HEAD -- "$rel" 2>/dev/null | grep '^+[^+]' | cut -c2- || true)
else
  added=$(cat -- "$rel")
fi
added=$(echo "$added" | grep -vE '^[[:space:]]*#' || true)
[[ -z "$added" ]] && exit 0

WARN=0
if grep -qE '\b[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\b' <<<"$added"; then
  echo "WARNING: this edit adds a hardcoded IP to $rel" >&2
  echo "  Use <PLACEHOLDER_NAME> — real values go in Vault or Kustomize overlays." >&2
  WARN=1
fi
if grep -qE '(password|secret|token|api.?key):[[:space:]]*[^$<{"'"'"'][^ ]{3,}' <<<"$added"; then
  echo "WARNING: this edit adds a possible hardcoded credential to $rel" >&2
  echo "  Use Vault/ExternalSecret — never commit real credentials." >&2
  WARN=1
fi
[[ $WARN -eq 0 ]] && exit 0 || exit 2
