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
  edit) hooks=(sh-check.sh) ;;
  stop) hooks=(secret-scan.sh semgrep-runner.sh) ;;
esac
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
input=$(cat)

skip() {
  [[ "$agent" == agy ]] && echo "{}"
  exit 0
}

# Fast-path: edit hook only checks *.sh files; avoid spawning python3/git on other edits.
if [[ "$event" == edit && "$input" != *'.sh"'* && "$input" != *".sh'"* ]]; then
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
# Names of the hooks this repo's own agent config runs on this event. Only commands
# under the event's key count, so a deny rule or an edit hook naming a script
# does not suppress the global stop hook.
case "$event" in
  edit) event_key=PostToolUse ;;
  stop) event_key=Stop ;;
esac
owned_names=$(python3 - "$event_key" "${own[@]}" <<'PY' 2>/dev/null
import json, re, sys
event, files = sys.argv[1], sys.argv[2:]
cmds = []
def under_event(node):
    if isinstance(node, dict):
        if isinstance(node.get("command"), str):
            cmds.append(node["command"])
        for v in node.values():
            under_event(v)
    elif isinstance(node, list):
        for v in node:
            under_event(v)
def find(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == event:
                under_event(v)
            else:
                find(v)
    elif isinstance(node, list):
        for v in node:
            find(v)
for f in files:
    try:
        with open(f, encoding="utf-8") as fh:
            find(json.load(fh))
    except (OSError, ValueError):
        continue
for c in cmds:
    for m in re.finditer(r"""(?:^|[\s/"'])([A-Za-z0-9_.-]+\.sh)(?=$|[\s"';&|)])""", c):
        print(m.group(1))
PY
)
owned() {
  local n
  local names=("$1")
  [[ "$1" == semgrep-runner.sh ]] && names+=(semgrep-guard.sh)
  for n in "${names[@]}"; do
    grep -qxF "$n" <<< "$owned_names" && return 0
  done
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

rc=0 replies=()
for h in "${run[@]}"; do
  if [[ "$agent" == claude ]]; then
    if [[ "$event" == stop ]]; then
      # Stop hooks ignore stdin; piping a large payload into them dies of SIGPIPE.
      bash "$here/$h" </dev/null; r=$?
    else
      printf '%s' "$input" | bash "$here/$h"; r=$?
    fi
  else
    out=$(printf '%s' "$input" | bash "$here/agent-hook.sh" "$agent" "$event" "$here/$h"); r=$?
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
