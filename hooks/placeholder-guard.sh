#!/usr/bin/env bash
# placeholder-guard.sh — PostToolUse: warn when an edit ADDS hardcoded IPs/credentials to YAML.
# Diff-aware: only lines this change introduces are checked, so committed values don't fire on every edit.
# Opt-in per repo: agent-harness.json `hooks.placeholder` {include, exclude}.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

input=$(cat)
file=$(printf '%s' "$input" | python3 -c "
import json,sys
d=json.load(sys.stdin)
i=d.get('tool_input',{})
print(i.get('path') or i.get('file_path') or '')
" 2>/dev/null) || file=""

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
if git ls-files --error-unmatch -- "$rel" &>/dev/null; then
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
