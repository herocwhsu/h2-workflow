#!/usr/bin/env bash
# verify-gate.sh — Stop hook: run the repo's verify commands (agent-harness.json `verify`).
# Wired by the repo itself (never from the user-level hook: the commands come from the repo, and
# wiring it is the repo's consent), via a shim that execs this file. Config: `hooks.verify` {include, exclude, deadline}.
# Runs when the turn changed a path hooks.verify covers, measured against the
# upstream merge-base plus untracked files, like the other Stop guards. Blocks
# (exit 2) on the first failing command with its last lines.
set -uo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=hook-lib.sh
source "$here/hook-lib.sh"
hook_input=$(mktemp)
trap 'rm -f "$hook_input"' EXIT
[[ -t 0 ]] || cat > "$hook_input"

cd "$REPO_ROOT" || exit 0
# the marker of a timeout counts only for the next try of the same stop, same session
timed_out="$(git rev-parse --git-dir 2>/dev/null || echo .git)/verify-timed-out"
session=$(sed -n 's/.*"session_id"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$hook_input")
again=""
grep -qE '"stop_hook_active"[[:space:]]*:[[:space:]]*true' "$hook_input" && again=1
[[ -n "$again" && -f "$timed_out" && "$(cat "$timed_out")" == "$session" ]] || rm -f "$timed_out"
# (after the marker above: a stop that skips must still forget an old timeout)
# The deadline stays below the hook's own timeout in the repo's settings: a hook that times out does not block.
load_cfg verify
DEADLINE="${VERIFY_DEADLINE:-${H_DEADLINE:-0}}"
[[ "$DEADLINE" -gt 0 ]] || DEADLINE=100

scoped_paths verify
if [[ -z "$SCOPED" ]]; then
  echo "  SKIP  verify: turn changed nothing it covers"
  exit 0
fi

# The merge-base list plus commands this turn added: a turn cannot drop the checks it must pass.
cmds=$(python3 "$here/hookcfg.py" verify-cmds "$REPO_ROOT") || { echo "verify: cannot read the verify commands (see above); the tree is NOT verified" >&2; exit 2; }
[[ -n "$cmds" ]] || { echo "  SKIP  verify: no verify commands in agent-harness.json"; exit 0; }

out_file=$(mktemp); results=$(mktemp)
trap 'rm -f "$out_file" "$results" "$hook_input"' EXIT
start=$(date +%s); failed=""
while IFS= read -r cmd; do
  t0=$(date +%s)
  # its own process group, so a timeout leaves nothing running
  python3 -c '
import os, signal, subprocess, sys
got, armed = [], False
def on(signum, _frame):
    got.append(signum)
    if armed:
        raise KeyboardInterrupt
for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(s, on)
p = subprocess.Popen(["bash", "-c", sys.argv[2]], stdin=subprocess.DEVNULL, start_new_session=True)
try:
    armed = True
    if got:
        raise KeyboardInterrupt
    sys.exit(p.wait(timeout=max(1, int(sys.argv[1]))) & 255)
except subprocess.TimeoutExpired:
    code = 124
except KeyboardInterrupt:
    code = 128 + got[0]
armed = False
try:
    os.killpg(p.pid, signal.SIGTERM)
    p.wait(timeout=5)
except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):  # EPERM: macOS, group dying
    pass
try:
    os.killpg(p.pid, signal.SIGKILL)  # whatever ignored TERM
except (ProcessLookupError, PermissionError):
    pass
sys.exit(code)
' "$(( DEADLINE - (t0 - start) ))" "$cmd" > "$out_file" 2>&1; rc=$?
  printf '%s\t%s\t%s\n' "$rc" "$(( $(date +%s) - t0 ))" "$cmd" >> "$results"
  if [[ $rc -ne 0 ]]; then failed="$cmd"; break; fi
done <<< "$cmds"
duration=$(( $(date +%s) - start ))

if [[ -n "$failed" && $(tail -1 "$results" | cut -f1) == 124 ]]; then
  # blocking again after a block would loop for as long as the run is this slow
  if [[ -n "$again" && -f "$timed_out" ]]; then
    rm -f "$timed_out"
    echo '{"systemMessage": "verify timed out twice: this tree is NOT verified. Run ./init.sh yourself."}'
    exit 0
  fi
  printf '%s' "$session" > "$timed_out"
  echo "verify did not finish within ${DEADLINE}s ('$failed'): the tree is NOT verified. Run it yourself and read the result — last lines:" >&2
  tail -20 "$out_file" >&2
  exit 2
fi
rm -f "$timed_out"

if [[ -n "$failed" ]]; then
  rc=$(tail -1 "$results" | cut -f1)
  echo "verify failed: '$failed' (exit $rc) — last lines:" >&2
  tail -40 "$out_file" >&2
  exit 2
fi
echo "  OK    verify passed (${duration}s)"
exit 0
