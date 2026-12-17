#!/usr/bin/env bash
# credentials/_store.sh — credential CRUD, a thin shell face on agent-cred.
# Source this file: source "$(dirname "$0")/_store.sh"
#
# Items live under the neutral namespace in credstore.py (common.agents), not under any
# repo name; reads fall back to the legacy namespace. Secrets go to agent-cred on stdin,
# never on a command line.
#
# Public API:
#   store_credential       <service-slug> <username> <password>
#   read_credential        <service-slug> <username>  → stdout: password (empty = not found)
#   read_credential_inline <service-slug> <username>  → stdout: command string that prints it
#   delete_credential      <service-slug> <username>
#   list_credentials                                   → prints service [account] lines
#   verify_credential      <service-slug> <username>  → exits 1 if not found

_STORE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
_AGENT_CRED="${AGENT_CRED:-$_STORE_DIR/agent-cred}"
export _KEYCHAIN_PREFIX="${_KEYCHAIN_PREFIX:-common.agents}"

# Published for anything that sources this file: service.sh sources _store.sh and
# nothing else, so it has no other way to reach the path.
_SKILLS_RUNTIME_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"

store_credential() {
  printf '%s' "$3" | "$_AGENT_CRED" put "$1" "$2"
}

read_credential() {
  "$_AGENT_CRED" get "$1" "$2" 2>/dev/null || true
}

# The stable symlink, not this checkout's path, so stored strings survive a move of the repo.
read_credential_inline() {
  echo "\"\${PI_CODING_AGENT_DIR:-\$HOME/.pi/agent}/bin/agent-cred\" get '$1' '$2' 2>/dev/null"
}

verify_credential() {
  local val
  val=$(read_credential "$1" "$2")
  if [[ -z "$val" ]]; then
    echo "  ✗ No credential found for $1 / $2" >&2
    return 1
  fi
  echo "  ✓ Credential found for $1 / $2 (value hidden)"
}

delete_credential() {
  local rc=0
  "$_AGENT_CRED" delete "$1" "$2" || rc=$?
  case $rc in
    0) echo "  ✓ deleted" ;;
    1) echo "  (not found)" ;;
    *) echo "  ✗ delete failed (agent-cred exit $rc); the credential may still exist" >&2; return 1 ;;
  esac
}

list_credentials() {
  echo "Stored credentials (namespace: ${_KEYCHAIN_PREFIX}, legacy names included):"
  local out rc=0
  out=$("$_AGENT_CRED" list 2>/dev/null) || rc=$?
  if [[ $rc -ne 0 ]]; then
    echo "  ✗ could not list credentials (agent-cred exit $rc)" >&2
    return 1
  fi
  if [[ -n "$out" ]]; then echo "$out" | sed 's/^/  /'; else echo "  (none)"; fi
}
