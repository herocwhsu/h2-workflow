#!/usr/bin/env bash
# update-all.sh — one-touch update of pi-workflow and everything it manages.
#
# Usage:
#   bash scripts/update-all.sh                  # pull, sync host, update Pi packages, gateways
#   bash scripts/update-all.sh --bump-external  # also move external skill pins to upstream HEAD
#   bash scripts/update-all.sh --pi             # also update pi itself and model catalogs
#   bash scripts/update-all.sh --clis           # also upgrade claude, codex, agy and kiro-cli, then re-run the permission tests
#   bash scripts/update-all.sh --check          # preview only: no pull, no installs, no restarts
#
# Each step runs even if an earlier one failed; the exit code is 1 if any step failed.

set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
BUMP=0; PI_SELF=0; CHECK=0; CLIS=0
for a in "$@"; do
  case "$a" in
    --bump-external) BUMP=1 ;;
    --pi) PI_SELF=1 ;;
    --clis) CLIS=1 ;;
    --check) CHECK=1 ;;
    -h|--help) sed -n '2,12p' "$0" | sed 's/^# \?//'; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

FAILED=()
CLI_NAMES=(claude codex agy kiro-cli)
cli_versions() {
  local c
  for c in "${CLI_NAMES[@]}"; do
    if command -v "$c" >/dev/null 2>&1; then echo "   $c: $("$c" --version 2>&1 | head -n1)"; else echo "   $c: not installed"; fi
  done
}
update_clis() {
  local c rc=0
  for c in "${CLI_NAMES[@]}"; do
    command -v "$c" >/dev/null 2>&1 || continue
    case "$c" in
      claude) claude update ;;
      codex) codex update ;;
      agy) agy update ;;
      kiro-cli) kiro-cli update ;;
    esac || { echo "!! $c update failed" >&2; rc=1; }
  done
  return $rc
}

step() {
  local name="$1"; shift
  echo "==> $name"
  "$@" || { echo "!! $name failed" >&2; FAILED+=("$name"); }
}

if [[ $CHECK -eq 1 ]]; then
  step "sync host (preview)" python3 "$HERE/sync-host.py" --check
  [[ $BUMP -eq 1 ]] && step "external skills (preview)" python3 "$HERE/bump-external-skills.py" --check
  if [[ $CLIS -eq 1 ]]; then echo "==> CLI versions"; cli_versions; kiro-cli update --check 2>/dev/null || true; fi
  echo "(preview only: Pi packages, kiro-gateway and kiro-acp were not touched)"
else
  [[ $BUMP -eq 1 ]] && step "bump external skills" python3 "$HERE/bump-external-skills.py"
  step "pull and sync host" python3 "$HERE/sync-host.py" --pull --apply
  if command -v pi >/dev/null 2>&1; then
    if [[ $PI_SELF -eq 1 ]]; then
      step "update pi and packages" env PI_WORKFLOW_DISABLE_AUTO_SYNC=1 pi update --all
    else
      step "update Pi packages" env PI_WORKFLOW_DISABLE_AUTO_SYNC=1 pi update --extensions
    fi
  else
    echo "-- pi not on PATH; skipping package update"
  fi
  if [[ $CLIS -eq 1 ]]; then
    echo "-- before:"; cli_versions
    step "update CLIs" update_clis
    echo "-- after:"; cli_versions
    step "permission tests" bash -c "cd '$HERE' && python3 -m unittest test_outside_agent_permissions test_outside_agent_sandbox"
  fi
  if [[ -f "${KIRO_GATEWAY_STATE_FILE:-$AGENT_DIR/kiro-gateway.state}" ]]; then
    step "update kiro-gateway" bash "$HERE/kiro-gateway/kiro-gateway.sh" update
  else
    echo "-- kiro-gateway not installed; skipping"
  fi
  if [[ -d "${KIRO_ACP_REPO_DIR:-$AGENT_DIR/kiro-acp}/.git" ]]; then
    step "update kiro-acp" bash "$HERE/kiro-acp/kiro-acp.sh" update
  else
    echo "-- kiro-acp not installed; skipping"
  fi
fi

if [[ ${#FAILED[@]} -gt 0 ]]; then
  echo "FAILED: ${FAILED[*]}" >&2
  exit 1
fi
echo "OK"
