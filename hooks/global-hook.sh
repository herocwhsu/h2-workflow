#!/usr/bin/env bash
# global-hook.sh — shared safety hooks for standalone Claude Code, Codex CLI, and agy
# Usage: global-hook.sh <claude|agy|codex> <edit|stop>
# Skips if the active repository already configures the same hook for this agent.
set -uo pipefail

agent="${1:-}" event="${2:-}"
case "$agent:$event" in
  claude:edit|claude:stop|agy:edit|agy:stop|codex:edit|codex:stop) ;;
  *) echo "global-hook.sh: usage: global-hook.sh <claude|agy|codex> <edit|stop>" >&2; exit 1 ;;
esac
case "$event" in
  edit) hook=sh-check.sh ;;
  stop) hook=secret-scan.sh ;;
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
for f in "${own[@]}"; do
  grep -qsE "(^|[/\" ])${hook//./\\.}([\"\\ ]|$)" "$f" && skip
done

if [[ "$agent" == claude ]]; then
  if [[ "$event" == stop && "${OUTSIDE_AGENT_PURPOSE:-}" == review ]]; then
    exit 0
  fi
  printf '%s' "$input" | bash "$here/$hook"
  exit $?
fi
printf '%s' "$input" | bash "$here/agent-hook.sh" "$agent" "$event" "$here/$hook"
