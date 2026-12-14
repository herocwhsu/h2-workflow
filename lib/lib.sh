#!/usr/bin/env bash
# lib.sh — runtime helpers for agent-skills-setup
# Copied into the runtime dir (~/.<.skills-repo-id>, default ~/.agent-skills-setup)
# by install.sh.
# Source this from a SKILL.md:
#   source ~/.agent-skills-setup/lib.sh

# ---------------------------------------------------------------------------
# slugify_url <url>
#   Convert any URL to a deterministic slug suitable for keychain service IDs.
#   BSD sed (macOS) treats `\+` literally, so the dash collapse is a no-op there
#   and runs of dashes survive; cred_provider.py mirrors that output.
#
#   slugify_url https://example-org.atlassian.net
#   → https---example-org-atlassian-net
# ---------------------------------------------------------------------------
slugify_url() {
  echo "$1" | sed 's|[^a-zA-Z0-9]|-|g;s/-\+/-/g;s/-$//'
}

# ---------------------------------------------------------------------------
# story_slug_from_summary <jira-summary>
#   Convert a Jira issue summary into a story-folder slug.
#   Lowercase, alphanumeric + dashes only, max 50 chars, no leading/trailing dash.
#
#   story_slug_from_summary "Add Camera Group Filter to Events API"
#   → add-camera-group-filter-to-events-api
# ---------------------------------------------------------------------------
story_slug_from_summary() {
  local summary="$1"
  echo "$summary" \
    | tr '[:upper:]' '[:lower:]' \
    | sed 's|[^a-z0-9]|-|g; s|-\{2,\}|-|g; s|^-||; s|-$||' \
    | cut -c1-50 \
    | sed 's|-$||'
}

# ---------------------------------------------------------------------------
# resolve_story_dir <JIRA-ID>
#   Echo the absolute path of ./docs/stories/<JIRA-ID>-<slug>/ for the given
#   Jira ID. The slug component is matched by glob; exactly one match is
#   required. Aborts with stderr message and returns 1 otherwise.
#
#   Skills should call this whenever they take a Jira ID argument and need to
#   resolve to the canonical story folder.
# ---------------------------------------------------------------------------
resolve_story_dir() {
  local jira_id="$1"
  if [[ -z "$jira_id" ]]; then
    echo "ERROR: resolve_story_dir requires a Jira ID argument" >&2
    return 1
  fi
  local matches=()
  shopt -s nullglob
  matches=( "./docs/stories/${jira_id}-"*/ )
  shopt -u nullglob
  case "${#matches[@]}" in
    0)
      echo "ERROR: no story folder for $jira_id under ./docs/stories/" >&2
      echo "  Run: /intake-jira-story $jira_id" >&2
      return 1
      ;;
    1)
      # Strip trailing slash for downstream concatenation.
      echo "${matches[0]%/}"
      ;;
    *)
      echo "ERROR: ambiguous story folders for $jira_id:" >&2
      printf "  %s\n" "${matches[@]}" >&2
      return 1
      ;;
  esac
}

# ---------------------------------------------------------------------------
# service_slug <prefix> <url>
#   Compose a service-prefixed slug.
#
#   service_slug jira https://example-org.atlassian.net
#   → jira-https---example-org-atlassian-net
# ---------------------------------------------------------------------------
service_slug() {
  echo "$1-$(slugify_url "$2")"
}

# ---------------------------------------------------------------------------
# find_html2md
#   Echo absolute path to html2md.py from whichever agent skills dir has it.
#   Prefers the intake/web-page/ layout in ANY agent dir before falling back
#   to the legacy fetch-page-to-markdown/ layout in ANY agent dir.
#   Returns 1 with stderr message if not found anywhere.
# ---------------------------------------------------------------------------
find_html2md() {
  local d
  for d in "$HOME/.kiro/skills" "$HOME/.claude/skills" "$HOME/.codex/skills" "$HOME/.gemini/antigravity-cli/skills"; do
    if [[ -f "$d/intake/web-page/html2md.py" ]]; then
      echo "$d/intake/web-page/html2md.py"
      return 0
    fi
  done
  for d in "$HOME/.kiro/skills" "$HOME/.claude/skills" "$HOME/.codex/skills" "$HOME/.gemini/antigravity-cli/skills"; do
    if [[ -f "$d/fetch-page-to-markdown/html2md.py" ]]; then
      echo "$d/fetch-page-to-markdown/html2md.py"
      return 0
    fi
  done
  echo "ERROR: html2md.py not found in any agent skills directory." >&2
  echo "  Run: bash scripts/install.sh" >&2
  return 1
}

# ---------------------------------------------------------------------------
# find_skill_dir <group>/<subcommand>
#   Echo the installed directory of a skill subcommand from whichever agent
#   skills dir has it, so a recipe never names one agent's path. The dirs are
#   symlinks into this repo, so any hit is the same tree.
#   Returns 1 with stderr message if not found anywhere.
# ---------------------------------------------------------------------------
# Resolve symlink so ~/.pi/agent/lib.sh finds <pi-workflow>/lib cleanly.
_LIB_SOURCE="${BASH_SOURCE[0]:-$0}"
while [[ -L "$_LIB_SOURCE" ]]; do
  _LIB_LINK=$(readlink "$_LIB_SOURCE")
  case "$_LIB_LINK" in
    /*) _LIB_SOURCE="$_LIB_LINK" ;;
    *)  _LIB_SOURCE="$(dirname "$_LIB_SOURCE")/$_LIB_LINK" ;;
  esac
done
_LIB_DIR="$(cd -P "$(dirname "$_LIB_SOURCE")" && pwd)"
_PI_WORKFLOW_ROOT="$(cd -P "$_LIB_DIR/.." && pwd)"

find_skill_dir() {
  local d leaf p
  if [[ -z "$1" || "$1" == *..* ]]; then
    echo "ERROR: find_skill_dir needs <skill> or <group>/<skill>, got '$1'." >&2
    return 1
  fi
  leaf="${1##*/}"
  for p in "$_PI_WORKFLOW_ROOT/skills/$1" \
           "$_PI_WORKFLOW_ROOT/skills/common/$leaf" \
           "$_PI_WORKFLOW_ROOT/skills/work/$leaf" \
           "$_PI_WORKFLOW_ROOT/skills/private/$leaf"; do
    if [[ -d "$p" ]]; then
      echo "$p"
      return 0
    fi
  done
  for d in "$HOME/.pi/agent/external-skills" "$HOME/.kiro/skills" "$HOME/.claude/skills" "${CODEX_HOME:-$HOME/.codex}/skills" "$HOME/.gemini/antigravity-cli/skills"; do
    if [[ -d "$d/$1" ]]; then
      echo "$d/$1"
      return 0
    fi
  done
  echo "ERROR: skill '$1' not found in pi-workflow or any agent skills directory." >&2
  return 1
}

# ---------------------------------------------------------------------------
# _skills_repo_id <dir>
#   Echo the repo identity recorded in <dir>/.skills-repo-id, or nothing.
#   Whitespace-stripped first line only, so a stray newline cannot break a match.
# ---------------------------------------------------------------------------
_skills_repo_id() {
  [[ -f "$1/.skills-repo-id" ]] || return 1
  head -1 "$1/.skills-repo-id" | tr -d '[:space:]'
}

# _own_repo_id
#   Echo the id of the repo this lib.sh belongs to, or nothing. The marker sits
#   beside this file in a runtime dir, or at the repo root when sourced from lib/.
_own_repo_id() {
  _skills_repo_id "$_LIB_DIR" || _skills_repo_id "$_LIB_DIR/.." || true
}

# ---------------------------------------------------------------------------
# _skills_runtime_dir
#   Echo THIS runtime's own state dir. Two repos installed on one machine must
#   not share config.sh, installed.txt, or a keychain prefix -- with one fixed
#   path the second install overwrote the first's marker and its skills then
#   resolved to the sibling's tree.
#
#   Derived from _own_repo_id. No marker means a pre-marker host: fall back to
#   the historical path so it keeps working.
# ---------------------------------------------------------------------------
_skills_runtime_dir() {
  local id
  id=$(_own_repo_id)
  echo "$HOME/.${id:-agent-skills-setup}"
}

# ---------------------------------------------------------------------------
# setup_repo_dir
#   Echo the absolute path of THIS runtime's own working tree.
#
#   Needed by skills that shell out to scripts/ (e.g. apidog_share_fetch.py):
#   those live outside skills/, so an installed skill symlink does not reach
#   them. Derived from that symlink rather than recorded at install time
#   because this file is *copied* to the runtime dir by install_runtime_dir --
#   it cannot resolve the repo from its own location, and a stale recorded path
#   would fail the way an undefined $REPO_DIR did: expanding to something
#   plausible that is not there.
#
#   Identity, not shape, is what selects the tree. Every repo built from this
#   one carries registry.txt + scripts/, so a shape check alone can hand a skill
#   the wrong sibling's scripts/. Each repo therefore ships .skills-repo-id
#   naming itself, install copies it into the runtime dir, and a candidate must
#   match the id beside this file. Renaming a fork updates one file, not a grep.
#
#   No marker beside this file means a pre-marker install: fall back to the old
#   shape check so an un-reinstalled host keeps working, and say so, because a
#   silent fallback is indistinguishable from a match.
# ---------------------------------------------------------------------------
setup_repo_dir() {
  if [[ -d "$_PI_WORKFLOW_ROOT/scripts" ]]; then
    echo "$_PI_WORKFLOW_ROOT"
    return 0
  fi
  echo "ERROR: pi-workflow scripts directory not found under $_PI_WORKFLOW_ROOT." >&2
  return 1
}

# Source _store.sh from pi-workflow/scripts/credentials/ (or alongside lib.sh).
# Keep _KEYCHAIN_PREFIX defaulting to agent-skills-setup so existing macOS
# Keychain / secret-tool entries keep working without re-authentication.
export _KEYCHAIN_PREFIX="${_KEYCHAIN_PREFIX:-agent-skills-setup}"
if [[ -f "$_PI_WORKFLOW_ROOT/scripts/credentials/_store.sh" ]]; then
  # shellcheck source=/dev/null
  source "$_PI_WORKFLOW_ROOT/scripts/credentials/_store.sh"
elif [[ -f "$_LIB_DIR/_store.sh" ]]; then
  # shellcheck source=/dev/null
  source "$_LIB_DIR/_store.sh"
fi

# ---------------------------------------------------------------------------
# load_config
#   Source ~/.pi/agent/config.sh (falling back to ~/.agent-skills-setup/config.sh)
#   into the current shell.
# ---------------------------------------------------------------------------
load_config() {
  local pi_cfg="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/config.sh"
  local legacy_cfg="$HOME/.agent-skills-setup/config.sh"
  local config=""
  if [[ -f "$pi_cfg" ]]; then
    config="$pi_cfg"
  elif [[ -f "$legacy_cfg" ]]; then
    config="$legacy_cfg"
  else
    echo "ERROR: $pi_cfg not found." >&2
    echo "  Run: bash $_PI_WORKFLOW_ROOT/scripts/credentials/service.sh <service> add" >&2
    return 1
  fi
  # shellcheck source=/dev/null
  source "$config"
}

# ---------------------------------------------------------------------------
# read_secret <slug> <user>
#   Echo the secret to stdout. Empty string if missing. Never logs.
# ---------------------------------------------------------------------------
read_secret() {
  read_credential "$1" "$2"
}

# ---------------------------------------------------------------------------
# require_secret <slug> <user> [hint]
#   Echo secret to stdout. If missing, print hint to stderr and return 1.
# ---------------------------------------------------------------------------
require_secret() {
  local slug="$1" user="$2" hint="${3:-bash scripts/setup-credentials.sh}"
  local pass
  pass=$(read_credential "$slug" "$user")
  if [[ -z "$pass" ]]; then
    echo "ERROR: credential not found at $slug for $user" >&2
    echo "  Run: $hint" >&2
    return 1
  fi
  echo "$pass"
}

# ---------------------------------------------------------------------------
# migrate_keychain
#   Rename keychain entries from agent-skills:* to this runtime's prefix.
#   Idempotent: no-op and silent if all entries already use new prefix.
#   Safe: only deletes old entry after new entry write succeeds.
# ---------------------------------------------------------------------------
migrate_keychain() {
  local count=0 os prefix
  os=$(uname -s)

  # Destination prefix follows THIS runtime's identity, never a fixed name.
  prefix="${_KEYCHAIN_PREFIX:-}"
  if [[ -z "$prefix" ]]; then
    prefix=$(_own_repo_id)
    prefix="${prefix:-agent-skills-setup}"
  fi

  case "$os" in
    Darwin)
      local entries
      entries=$(security dump-keychain 2>/dev/null | python3 -c "
import sys, re
out = []
for entry in sys.stdin.read().split('keychain:'):
    s = re.search(r'\"svce\"<blob>=\"(agent-skills:[^\"]+)\"', entry)
    a = re.search(r'\"acct\"<blob>=\"([^\"]+)\"', entry)
    if s and a:
        out.append(s.group(1) + '\t' + a.group(1))
print('\n'.join(out))
" 2>/dev/null)

      while IFS=$'\t' read -r svc user; do
        [[ -z "$svc" ]] && continue
        local newsvc="${prefix}:${svc#agent-skills:}"
        local pass
        pass=$(security find-generic-password -s "$svc" -a "$user" -w 2>/dev/null) || continue
        if security add-generic-password -s "$newsvc" -a "$user" -w "$pass" 2>/dev/null; then
          security delete-generic-password -s "$svc" -a "$user" 2>/dev/null
          count=$((count + 1))
        fi
      done <<< "$entries"
      ;;
    Linux)
      # secret-tool has no enumerate-by-prefix; Linux users re-add credentials manually.
      :
      ;;
  esac

  if [[ $count -gt 0 ]]; then
    echo "  ✓ migrated $count keychain entries: agent-skills: → ${prefix}:"
  fi
}
