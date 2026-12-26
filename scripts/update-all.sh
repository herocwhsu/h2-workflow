#!/usr/bin/env bash
# update-all.sh — one-touch update of h2-workflow and everything it manages.
#
# Usage:
#   bash scripts/update-all.sh                  # pull, sync host, update Pi packages, gateways
#   bash scripts/update-all.sh --bump-external  # also move external skill pins to upstream HEAD
#   bash scripts/update-all.sh --pi             # also update pi itself and model catalogs
#   bash scripts/update-all.sh --clis           # also upgrade claude, codex, agy and kiro-cli, then re-run the permission tests
#   bash scripts/update-all.sh --check          # preview only: no pull, no installs, no restarts; prints current vs latest versions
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
    -h|--help) sed -n '2,12p' "$0" | sed -E 's/^# ?//'; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

FAILED=()
CLI_NAMES=(claude codex agy kiro-cli)

run_timeout() {
  local secs="$1"; shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$secs" "$@"
  elif command -v gtimeout >/dev/null 2>&1; then
    gtimeout "$secs" "$@"
  else
    "$@"
  fi
}

cli_versions() {
  local c
  for c in "${CLI_NAMES[@]}"; do
    if command -v "$c" >/dev/null 2>&1; then echo "   $c: $("$c" --version 2>&1 | head -n1)"; else echo "   $c: not installed"; fi
  done
}

semver() { grep -Eo '[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' | head -n1; }
npm_latest() { command -v npm >/dev/null 2>&1 && run_timeout 30 npm view "$1" version 2>/dev/null | semver; }
version_row() {
  local name="$1" cur="$2" latest="$3" status
  if [[ -z "$cur" ]]; then cur="-"; latest="-"; status="not installed"
  elif [[ -z "$latest" ]]; then latest="?"; status="latest unknown"
  elif [[ "$cur" == "$latest" ]]; then status="up to date"
  else status="UPDATE AVAILABLE"; fi
  printf '   %-22s %-12s %-12s %s\n' "$name" "$cur" "$latest" "$status"
}
cli_current() { command -v "$1" >/dev/null 2>&1 && "$1" --version 2>&1 | semver; }
show_version_table() {
  printf '   %-22s %-12s %-12s %s\n' tool current latest status
  version_row pi "$(cli_current pi)" "$(npm_latest @earendil-works/pi-coding-agent)"
  local pkg dir cur
  for pkg in $(python3 - "$HERE/../host-config.json" <<'PY'
import json, sys
for p in json.load(open(sys.argv[1])).get("packages", []):
    if isinstance(p, str) and p.startswith("npm:"):
        print(p[4:])
PY
  ); do
    cur=""
    for dir in "$AGENT_DIR/npm/node_modules/$pkg" "$(npm root -g 2>/dev/null)/$pkg"; do
      [[ -f "$dir/package.json" ]] && { cur="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["version"])' "$dir/package.json" 2>/dev/null)"; break; }
    done
    version_row "$pkg" "$cur" "$(npm_latest "$pkg")"
  done
  version_row claude "$(cli_current claude)" "$(npm_latest @anthropic-ai/claude-code)"
  version_row codex "$(cli_current codex)" "$(npm_latest @openai/codex)"
  version_row agy "$(cli_current agy)" ""
  version_row kiro-cli "$(cli_current kiro-cli)" ""
  echo "   (agy and kiro-cli have no way to query their latest version; run \`agy update\` / \`kiro-cli update\` to check)"
}

update_clis() {
  local c rc=0
  for c in "${CLI_NAMES[@]}"; do
    command -v "$c" >/dev/null 2>&1 || continue
    case "$c" in
      claude) run_timeout 600 claude update </dev/null ;;
      codex) run_timeout 600 codex update </dev/null ;;
      agy) run_timeout 600 agy update </dev/null ;;
      kiro-cli) run_timeout 600 kiro-cli update --non-interactive </dev/null ;;
    esac || {
      echo "!! $c update failed" >&2; rc=1
      # kiro-cli replaces its .app bundle, which macOS blocks without App Management (never prompted over SSH).
      if [[ "$c" == kiro-cli && "$(uname)" == Darwin ]]; then
        echo "   hint: grant App Management to your terminal (or to /usr/libexec/sshd-keygen-wrapper over SSH) in System Settings > Privacy & Security, or run \`kiro-cli update\` from a local Terminal" >&2
      fi
    }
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
  echo "==> versions"; show_version_table
  echo "(preview only: Pi packages, kiro-gateway and kiro-acp were not touched)"
else
  echo "==> pull and sync host"
  python3 "$HERE/sync-host.py" --pull --apply || { rc=$?; echo "!! pull and sync host failed" >&2; exit "$rc"; }
  if [[ $BUMP -eq 1 ]]; then
    step "bump external skills" python3 "$HERE/bump-external-skills.py"
    step "sync bumped external skills" python3 "$HERE/sync-host.py" --apply
  fi
  if command -v pi >/dev/null 2>&1; then
    if [[ $PI_SELF -eq 1 ]]; then
      step "update pi and packages" env H2_WORKFLOW_DISABLE_AUTO_SYNC=1 pi update --all
    else
      step "update Pi packages" env H2_WORKFLOW_DISABLE_AUTO_SYNC=1 pi update --extensions
    fi
  else
    echo "-- pi not on PATH; skipping package update"
  fi
  if [[ $CLIS -eq 1 ]]; then
    echo "-- before:"; cli_versions
    step "update CLIs" update_clis
    echo "-- after:"; cli_versions
    step "permission tests" bash -c 'cd "$1" && python3 -m unittest test_outside_agent_permissions test_outside_agent_sandbox' _ "$HERE"
  fi
  if [[ "$(PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}" python3 -c 'import host_local; print(host_local.kiro_mode())')" == local ]]; then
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
