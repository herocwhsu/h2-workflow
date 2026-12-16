#!/usr/bin/env bash
# update-all.sh — one-touch update of pi-workflow and everything it manages.
#
# Usage:
#   bash scripts/update-all.sh                  # pull, sync host, update Pi packages, gateways
#   bash scripts/update-all.sh --bump-external  # also move external skill pins to upstream HEAD
#   bash scripts/update-all.sh --pi             # also update pi itself and model catalogs
#   bash scripts/update-all.sh --check          # preview only: no pull, no installs, no restarts
#
# Each step runs even if an earlier one failed; the exit code is 1 if any step failed.

set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
BUMP=0; PI_SELF=0; CHECK=0
for a in "$@"; do
  case "$a" in
    --bump-external) BUMP=1 ;;
    --pi) PI_SELF=1 ;;
    --check) CHECK=1 ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \?//'; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

FAILED=()
step() {
  local name="$1"; shift
  echo "==> $name"
  "$@" || { echo "!! $name failed" >&2; FAILED+=("$name"); }
}

if [[ $CHECK -eq 1 ]]; then
  step "sync host (preview)" python3 "$HERE/sync-host.py" --check
  [[ $BUMP -eq 1 ]] && step "external skills (preview)" python3 "$HERE/bump-external-skills.py" --check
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
