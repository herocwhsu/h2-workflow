#!/usr/bin/env bash
# global-hook.sh — shared safety hooks for standalone Claude Code, Codex CLI, and agy
# Usage: global-hook.sh <claude|agy|codex> <edit|stop>
# Skips each hook the active repository already configures for this agent.
set -uo pipefail

agent="${1:-}" event="${2:-}"
case "$agent:$event" in
  claude:edit|claude:stop|agy:edit|agy:stop|codex:edit|codex:stop) ;;
  *) echo "global-hook.sh: usage: global-hook.sh <claude|agy|codex> <edit|stop>" >&2; exit 1 ;;
esac
case "$event" in
  edit) hooks=(sh-check.sh placeholder-guard.sh) ;;
  stop) hooks=(secret-scan.sh semgrep-runner.sh checkov-guard.sh) ;;
esac
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
input=$(cat)

skip() {
  [[ "$agent" == agy ]] && echo "{}"
  exit 0
}

# Fast-path: the edit hooks only check *.sh and YAML files; avoid spawning python3/git on other edits.
# An extension followed by a non-identifier character: a Codex apply_patch names files inside
# patch text (`foo.sh\n`), not quoted; `.shift()` or `.shape` must not count.
if [[ "$event" == edit && "$input" != *.sh[!A-Za-z0-9_]* && "$input" != *.sh \
  && "$input" != *.yaml[!A-Za-z0-9_]* && "$input" != *.yaml \
  && "$input" != *.yml[!A-Za-z0-9_]* && "$input" != *.yml ]]; then
  skip
fi

dir=$(printf '%s' "$input" | python3 -c '
import json, os, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
i = d.get("tool_input") or {}
a = (d.get("toolCall") or {}).get("args") or {}
f = i.get("file_path") or i.get("path") or a.get("TargetFile") or a.get("AbsolutePath")
if isinstance(f, str) and os.path.isabs(f):
    print(os.path.dirname(f))
else:
    print(d.get("cwd") or (d.get("workspacePaths") or [""])[0])
' 2>/dev/null)
[[ -n "$dir" && -d "$dir" ]] || dir="$PWD"
root=$(git -C "$dir" rev-parse --show-toplevel 2>/dev/null) || root="$dir"
cd "$root" || skip

case "$agent" in
  claude) own=(.claude/settings.json .claude/settings.local.json) ;;
  agy)    own=(.agents/hooks.json) ;;
  codex)  own=(.codex/hooks.json) ;;
esac
# Hooks this repo's own agent config runs on this event (see owned-hooks.py).
case "$event" in
  edit) event_key=PostToolUse ;;
  stop) event_key=Stop ;;
esac
present=()
for f in "${own[@]}"; do
  [[ -f "$f" ]] && present+=("$f")
done
owned_names=""
if [[ ${#present[@]} -gt 0 ]]; then
  owned_names=$'\n'$(python3 "$here/owned-hooks.py" "$event_key" "${present[@]}" 2>/dev/null)$'\n'
fi
owned() {
  case "$owned_names" in
    *$'\n'"$1"$'\n'*) return 0 ;;
  esac
  [[ "$1" == semgrep-runner.sh ]] && case "$owned_names" in
    *$'\n'semgrep-guard.sh$'\n'*) return 0 ;;
  esac
  return 1
}
run=()
for h in "${hooks[@]}"; do
  owned "$h" || run+=("$h")
done
[[ ${#run[@]} -gt 0 ]] || skip

if [[ "$agent" == claude && "$event" == stop && "${OUTSIDE_AGENT_PURPOSE:-}" == review ]]; then
  exit 0
fi

# One registration timeout covers every check of a Stop event (see cli_hooks.py), and a hook that
# outlives it is dropped silently, with the checks behind it. Each check gets a deadline inside
# the budget instead; the longest needed is 150 s.
budget="${H2_HOOK_BUDGET:-280}"
[[ "$budget" =~ ^[0-9]+$ ]] && budget=$((10#$budget)) || budget=280
started=$SECONDS
cap_of() {
  case "$1" in
    checkov-guard.sh) echo 150 ;;
    *) echo 100 ;;
  esac
}
within() { # <hook> <command...>: the command under the hook's deadline
  local h="$1" secs; shift
  if [[ "$event" == edit ]]; then
    secs=45
  else
    secs=$(( budget - (SECONDS - started) - 10 ))
    [[ "$secs" -le "$(cap_of "$h")" ]] || secs=$(cap_of "$h")
    if [[ "$secs" -lt 1 ]]; then
      echo "$h: skipped, the ${budget}s hook budget is used up" >&2
      return 1
    fi
  fi
  python3 "$here/deadline.py" "$secs" "$@"
}

rc=0 replies=()
for h in "${run[@]}"; do
  if [[ "$agent" == claude ]]; then
    if [[ "$event" == stop ]]; then
      # Stop hooks ignore stdin; piping a large payload into them dies of SIGPIPE.
      within "$h" bash "$here/$h" </dev/null; r=$?
    else
      printf '%s' "$input" | within "$h" bash "$here/$h"; r=$?
    fi
  else
    out=$(printf '%s' "$input" | within "$h" bash "$here/agent-hook.sh" "$agent" "$event" "$here/$h"); r=$?
    if [[ "$agent" == agy && "$event" == stop ]]; then
      [[ -n "$out" && "$out" != "{}" ]] && replies+=("$out")
    elif [[ -n "$out" ]]; then
      printf '%s\n' "$out"
    fi
  fi
  if [[ $r -eq 2 ]]; then rc=2; elif [[ $r -ne 0 && $rc -eq 0 ]]; then rc=$r; fi
done

if [[ "$agent" == agy && "$event" == stop ]]; then
  # agy reads exactly one JSON reply: merge the blocking reasons into it.
  if [[ ${#replies[@]} -eq 0 ]]; then
    echo "{}"
  else
    python3 -c '
import json, sys
reasons = []
for reply in sys.argv[1:]:
    for line in reversed(reply.splitlines()):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("reason"):
            reasons.append(str(d["reason"]))
            break
print(json.dumps({"decision": "continue", "reason": "\n\n".join(reasons)}) if reasons else "{}")
' "${replies[@]}"
  fi
  exit 0
fi
exit "$rc"
