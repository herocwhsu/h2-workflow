#!/usr/bin/env bash
# setup-host.sh — Bootstrap Pi + h2-workflow on macOS or Linux.
#
# Delegates host reconciliation (models.json, workflow-env.sh, shell rc fence,
# CLI Langfuse sync hooks, declared Pi packages) to scripts/sync-host.py so
# initial bootstrap and automatic post-sync updates share one source of truth.
#
# Usage:
#   bash scripts/setup-host.sh
#   bash scripts/setup-host.sh --skip-models
#   bash scripts/setup-host.sh --with-rules
#   bash scripts/setup-host.sh --git git:github.com/<user>/h2-workflow
#   bash scripts/setup-host.sh --profile work
#   bash scripts/setup-host.sh --check
#   bash scripts/setup-host.sh --uninstall   # remove fence, hooks, symlinks (add --check to preview)

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PACKAGE_SPEC="$REPO_DIR"
SYNC_ARGS=()
CHECK_ONLY=0
UNINSTALL=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-models|--skip-env|--skip-shell-rc|--skip-hooks|--skip-packages|--with-rules|--pull)
      SYNC_ARGS+=("$1"); shift ;;
    --check)
      CHECK_ONLY=1; SYNC_ARGS+=("--check"); shift ;;
    --uninstall)
      UNINSTALL=1; SYNC_ARGS+=("--uninstall"); shift ;;
    --git)
      PACKAGE_SPEC="$2"; shift 2 ;;
    --key-mode|--shell-rc|--profile)
      SYNC_ARGS+=("$1" "$2"); shift 2 ;;
    -h|--help)
      sed -n '2,15p' "$0" | sed 's/^# \?//'
      exit 0 ;;
    *)
      echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

if [[ "$CHECK_ONLY" -eq 0 && "$UNINSTALL" -eq 0 ]]; then
  SYNC_ARGS=("--apply" ${SYNC_ARGS[@]+"${SYNC_ARGS[@]}"})
fi

python3 "$REPO_DIR/scripts/sync-host.py" --repo-dir "$REPO_DIR" ${SYNC_ARGS[@]+"${SYNC_ARGS[@]}"}

if [[ "$CHECK_ONLY" -eq 1 || "$UNINSTALL" -eq 1 ]]; then
  if [[ "$UNINSTALL" -eq 1 && "$CHECK_ONLY" -eq 0 ]] && command -v pi >/dev/null 2>&1; then
    echo "[setup-host] Host files removed. To drop the Pi package too: pi remove $PACKAGE_SPEC"
  fi
  exit 0
fi

if [[ ! -f "${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/outside-agents.conf" ]] &&
   ! PYTHONPATH="$REPO_DIR/scripts${PYTHONPATH:+:$PYTHONPATH}" python3 -c 'import host_local; raise SystemExit(0 if "outsideAgents" in host_local.load() else 1)'; then
  echo "[setup-host] No outside agents configured yet. Detect usable outside agents with: bash $REPO_DIR/scripts/outside-agent.sh init"
fi

if ! command -v pi >/dev/null 2>&1; then
  echo "[setup-host] 'pi' binary not found on PATH."
  echo "  Install Pi first: curl -fsSL https://pi.dev/install.sh | sh"
  echo "  Then run:         pi install $PACKAGE_SPEC"
  echo "[setup-host] PARTIAL: host files were written but the Pi package is not installed." >&2
  exit 3
fi

echo "[setup-host] Installing Pi package: $PACKAGE_SPEC"
pi install "$PACKAGE_SPEC"
echo "[setup-host] Done. Run /reload inside Pi (or restart pi) and check /model."
