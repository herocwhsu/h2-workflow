#!/usr/bin/env bash
# checkov-guard.sh — Stop hook: IaC misconfiguration scan on K8s manifests.
# Opt-in per repo: agent-harness.json `hooks.checkov` {dir, baseline, include, exclude, skipChecks}.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC2034  # read by hook-lib.sh
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
# shellcheck source=hook-lib.sh
source "$here/hook-lib.sh"
load_cfg checkov
command -v checkov &>/dev/null || { echo "  SKIP  checkov not installed"; exit 0; }

scoped_paths checkov
if [[ -z "$SCOPED" ]]; then
  echo "  SKIP  turn changed nothing in scope"
  exit 0
fi

echo "=== Checkov IaC scan ==="
# The baseline holds pre-existing findings so only NEW misconfigurations fail. It is read as of the
# merge-base: a turn that could write its own baseline could whitelist its own findings.
BASELINE_ARGS=()
BASELINE_TMP=$(mktemp)
CONFIG_TMP=$(mktemp)
trap 'rm -f "$BASELINE_TMP" "$CONFIG_TMP"' EXIT
# .checkov.yaml in the repo root is picked up by checkov itself (soft-fail, skip lists): pass the
# merge-base copy, or an empty one, so a turn cannot write its own.
python3 "$here/hookcfg.py" show "$REPO_ROOT" .checkov.yaml > "$CONFIG_TMP" 2>/dev/null || echo '{}' > "$CONFIG_TMP"
if python3 "$here/hookcfg.py" show "$REPO_ROOT" "$H_BASELINE" > "$BASELINE_TMP" 2>/dev/null; then
  BASELINE_ARGS=(--baseline "$BASELINE_TMP")
  if [[ -f "$REPO_ROOT/$H_BASELINE" ]] && ! cmp -s "$BASELINE_TMP" "$REPO_ROOT/$H_BASELINE"; then
    echo "  NOTE  $H_BASELINE changed in this turn; the pushed version is used until it is pushed" >&2
  fi
fi
# Only stderr reaches the model on exit 2, so the findings are re-emitted there.
if ! CK_OUT=$(checkov -d "$H_DIR" \
    --framework kubernetes \
    --quiet --compact \
    --config-file "$CONFIG_TMP" \
    --skip-check "$H_SKIP" \
    ${BASELINE_ARGS[@]+"${BASELINE_ARGS[@]}"} \
    2>&1); then
  echo "checkov findings:" >&2
  # A grep matching nothing exits 1, which under `set -e` would exit the hook with 1 (not blocking).
  if ! printf '%s\n' "$CK_OUT" | grep -B1 -A2 'FAILED for resource' | head -40 >&2; then
    printf '%s\n' "$CK_OUT" | tail -20 >&2
  fi
  exit 2
fi
echo "  OK  checkov"
