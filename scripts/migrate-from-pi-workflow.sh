#!/usr/bin/env bash
# migrate-from-pi-workflow.sh — One-time host migration from pi-workflow -> h2-workflow
# and rewritten git history sync (h2-workflow + kiro-gateway) + credential migration.
#
# Usage:
#   bash migrate-from-pi-workflow.sh [--dry-run] [--skip-cred-migrate] [--project-dir ~/Project]
set -euo pipefail

DRY_RUN=0
SKIP_CRED=0
PROJECT_DIR="${PROJECT_DIR:-$HOME/Project}"
PI_AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
H2_REMOTE="${H2_WORKFLOW_REMOTE:-git@github.com:herocwhsu/h2-workflow.git}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --skip-cred-migrate) SKIP_CRED=1 ;;
    --project-dir)
      PROJECT_DIR="${2:?--project-dir requires a path}"
      shift
      ;;
    -h|--help)
      sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
  shift
done

run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

OLD_DIR="$PROJECT_DIR/pi-workflow"
NEW_DIR="$PROJECT_DIR/h2-workflow"

echo "==> Project dir: $PROJECT_DIR (dry_run=$DRY_RUN)"

# 1. Cleanly remove old pi-workflow links/fences and move repo if still at old path.
if [[ -d "$OLD_DIR" ]]; then
  if [[ -e "$NEW_DIR" ]]; then
    echo "ERROR: Both $OLD_DIR and $NEW_DIR exist; resolve manually first." >&2
    exit 1
  fi
  if [[ -f "$OLD_DIR/scripts/sync-host.py" ]]; then
    run python3 "$OLD_DIR/scripts/sync-host.py" --uninstall
  fi
  run mv "$OLD_DIR" "$NEW_DIR"
elif [[ ! -d "$NEW_DIR" ]]; then
  echo "ERROR: Neither $OLD_DIR nor $NEW_DIR exists." >&2
  exit 1
fi

# 2. Point origin to h2-workflow and sync to rewritten main.
run git -C "$NEW_DIR" remote set-url origin "$H2_REMOTE"
run git -C "$NEW_DIR" fetch origin
run git -C "$NEW_DIR" reset --hard origin/main

# 3. Update Pi settings.json package path (Project/pi-workflow -> Project/h2-workflow).
SETTINGS_JSON="$PI_AGENT_DIR/settings.json"
if [[ -f "$SETTINGS_JSON" ]] && grep -q 'Project/pi-workflow' "$SETTINGS_JSON"; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] update Project/pi-workflow -> Project/h2-workflow in $SETTINGS_JSON"
  else
    python3 - "$SETTINGS_JSON" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
p.write_text(p.read_text(encoding="utf-8").replace("Project/pi-workflow", "Project/h2-workflow"), encoding="utf-8")
PY
    echo "Updated $SETTINGS_JSON"
  fi
fi

# 4. Re-sync host links, hooks, shell env, and state file.
run python3 "$NEW_DIR/scripts/sync-host.py" --with-rules

# 5. Migrate legacy agent-skills-setup:* credentials to common.agents:* (copy-only).
AGENT_CRED="$PI_AGENT_DIR/bin/agent-cred"
if [[ "$SKIP_CRED" -eq 0 && -x "$AGENT_CRED" ]]; then
  if [[ "$(uname -s)" == "Darwin" ]]; then
    run "$AGENT_CRED" migrate --apply --include-keychain
  else
    run "$AGENT_CRED" migrate --apply
  fi
fi

# 6. Sync sibling repos if present on this host.
if [[ -d "$PROJECT_DIR/kiro-gateway/.git" ]]; then
  run git -C "$PROJECT_DIR/kiro-gateway" fetch origin
  run git -C "$PROJECT_DIR/kiro-gateway" reset --hard origin/main
fi
for sibling in agent-native confluence; do
  if [[ -d "$PROJECT_DIR/$sibling/.git" ]]; then
    run git -C "$PROJECT_DIR/$sibling" pull --ff-only
  fi
done

# 7. Warn about any manual shell rc references left over.
for rc in "$HOME/.zshrc" "$HOME/.bashrc"; do
  if [[ -f "$rc" ]] && grep -qE 'agent-skills-setup|pi-workflow' "$rc"; then
    echo "NOTE: Found manual legacy references in $rc — review and update:"
    grep -nE 'agent-skills-setup|pi-workflow' "$rc" || true
  fi
done

echo "==> Done. Restart Pi (or run /reload) and open a new shell (or source your rc file)."
