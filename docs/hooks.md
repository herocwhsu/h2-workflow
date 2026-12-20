# Shared hooks and per-repo settings

Generic checks live here; a repo keeps only what is its own. Repo settings are the `hooks` block of its `agent-harness.json`.

## What runs where

| Check | Event | Registered by | Runs when |
|---|---|---|---|
| `sh-check.sh` | edit | user-level `global-hook.sh` | a `.sh` file is edited |
| `placeholder-guard.sh` | edit | user-level | a YAML file is edited and `hooks.placeholder` exists |
| `secret-scan.sh` | stop | user-level | always (settings optional) |
| `semgrep-runner.sh` | stop | user-level | `semgrep` block exists |
| `checkov-guard.sh` | stop | user-level | `hooks.checkov` exists |
| `verify-gate.sh` | stop | **the repo**, through a shim | `hooks.verify` exists |

`sync-host.py` registers `global-hook.sh <claude|codex|agy> <edit|stop>` once per user. The Pi gate (`extensions/harness-gates.ts`) runs the same scripts from the same file.

`verify-gate.sh` is never run by the user-level hook: it executes the `verify` commands the repo declares, and a user-level hook running commands from any cloned repo would bypass the agent's own trust prompt. The repo opts in by wiring it itself, with its own timeout:

```bash
#!/usr/bin/env bash
# .claude/hooks/verify-gate.sh
gate="${H2_WORKFLOW_DIR:-$HOME/.pi/agent/git/github.com/herocwhsu/h2-workflow}/hooks/verify-gate.sh"
[[ -f "$gate" ]] || { echo "verify-gate: h2-workflow is not installed ($gate); the tree is NOT verified" >&2; exit 2; }
exec bash "$gate"
```

## Inherit and override

1. **Inherit**: with no settings, a check uses its defaults; a check that needs settings stays off until the repo adds its block.
2. **Override a value**: set the key in the repo's block.
3. **Turn one off**: `"enabled": false`.
4. **Replace it**: wire a script of the same name in the repo's own `.claude/settings.json`, `.codex/hooks.json` or `.agents/hooks.json`; `global-hook.sh` then skips its own copy of that name (`semgrep-runner.sh` also yields to `semgrep-guard.sh`).

## Settings

```json
{
  "hooks": {
    "schema": 1,
    "verify":      { "include": ["services/**", "scripts/**", "init.sh"], "deadline": 540 },
    "checkov":     { "dir": "apps", "baseline": "apps/.checkov.baseline", "include": ["apps/**/*.yaml"], "skipChecks": ["CKV_K8S_8"] },
    "placeholder": { "include": ["apps/**/deploy/k8s/**"], "exclude": ["**/fixtures/"] },
    "secretScan":  { "scope": "branch", "osv": "npm", "osvDir": "apps" }
  }
}
```

- `include` / `exclude` are the same gitignore-style globs as `semgrep.include` (`*`, `?`, `**` as a whole segment, a trailing `/`); an invalid one is an error, never a silent mismatch. Defaults: `verify` every path, `checkov` and `placeholder` every YAML file (under `dir` for checkov).
- `verify.deadline` (seconds, default 100): the time its commands get. Keep it below the timeout in the repo's hook registration: a hook that times out does not block, so on a deadline the gate blocks once itself ("NOT verified") and lets a second try pass with a warning.
- `checkov.dir`, `baseline`, `osvDir`: repo-relative paths that must stay inside the repo (a symlink out is refused). `baseline` defaults to `<dir>/.checkov.baseline`; `skipChecks` defaults to `CKV_K8S_8, _9, _10, _28`.
- `secretScan.scope`: `worktree` (default: staged, unstaged and untracked files), `branch` (everything since the merge-base with upstream, so a session cannot commit a secret and then stop), `tree`. `osv`: `off` (default), `npm`, `recursive`. `SECRET_SCAN_SCOPE`, `OSV_SCOPE` and `OSV_NPM_SCAN_DIR` in the environment win over the file.
- An unknown key, a wrong type, a newer `schema` or a path outside the repo makes the hook exit 2 with the reason: a typo cannot switch a gate off. `check-repo-harness.py` reports the same errors.

**A turn cannot weaken its own gate.** `agent-harness.json` is repo content the agent can edit. When its `hooks` block differs from the one at the merge-base with upstream, the merge-base block is used (with a note) until the change is pushed. A block that is new in this turn applies at once, since there is nothing to weaken.

## Time

A Stop hook that outlives its registered timeout is dropped silently and the checks behind it never run. `global-hook.sh` therefore runs each check under `deadline.py` inside a 280 s budget (`H2_HOOK_BUDGET`; 100 s per check, 150 s for checkov); a check that runs out of time or budget says so on stderr and exits 1 (shown, not blocking). `sync-host.py` registers the Stop hook with a 300 s timeout (`GLOBAL_STOP_TIMEOUT`). Claude Code accepts hook timeouts well above 600 s (measured: a 1500 s timeout let a 665 s hook finish); Codex and agy limits are not measured.

## Limits

- Stop hooks only see the repo the session started in. A job that edits a second repo through `--add-dir` has no gate there; run the same checks on it after the agent finishes: `echo '{"cwd": "/path/to/repo"}' | bash hooks/global-hook.sh claude stop` (exit 2 means blocked, the reasons are on stderr).
- The user-level hooks run from the installed h2-workflow (`~/.pi/agent/git/github.com/herocwhsu/h2-workflow`), not from a dev checkout; a change takes effect after `pi update --extensions` or `update-all.sh`. A repo that deletes its own copy before the installed copy knows the `hooks` block loses that check, so update first.
