# Open work

Handover list for the next session. Remove an item when it is done.

## Waiting on someone else

- **hangar**: branch `docs/hooks-shared-note` (worktree `../hangar-wt/docs-hooks-note`, rebased on `origin/main`) updates `docs/hooks.md` for the semgrep move and restates the commit format in `AGENTS.md`. Push to `main` per hangar's `docs/sessions.md` when approved.
- **atelier**: branch `docs/commit-format` (worktree `../atelier-wt/docs-commit-format`) restates the commit format in `AGENTS.md`. Push when approved.
- **firstdigital-zen**: two files are staged (`.agents/rules/acoustic-invariants.md`, `scripts/archive/diagnostics/consult_outside_claude.py`) pointing `outside-agent.sh` at the h2-workflow install. Its pre-commit hook needs rendered audio, so the commit is left to the other account. Also stale there: Invariant 7 (a 24-hour budget from 2026-10-23) and the archived script's `--timeout 180` (the minimum is now 1200).

## Check after the Pi restart

- `/agents` lists each role's model, the host-models cache and usage limits, and no `kiro-claude` on a host without the Kiro key.
- Reviewer problems seen on this host, not yet investigated:
  - `reviewer-edge` (subagent on `antigravity/gemini-4-neon`) twice returned an empty answer.
  - `outside_agent` reviews on `agy:gemini` with `allowExec` stopped on `tool refused` (see `~/.pi/agent/state/outside-agent-runs.jsonl`).

## Next improvements (ranked)

1. **C11, shared hooks: cut over hangar and atelier.** h2-workflow now has `checkov-guard`, `placeholder-guard`, `verify-gate` and a configurable `secret-scan` (see [hooks.md](hooks.md)); the repos still run their own copies. Order: push h2-workflow, `pi update --extensions` (the user-level hooks run the installed copy), then per repo in one commit: add the `hooks` block to `agent-harness.json` (hangar: `verify` include list + `deadline` 540, `checkov`, `secretScan.scope=branch`, semgrep `include`; atelier: `checkov.dir=apps`, `placeholder.include=["*/deploy/k8s/*"]`, `secretScan.scope=branch` + `osv=npm` + `osvDir=apps`, `verify.deadline=100`), replace `verify-gate.sh` with the 4-line shim from hooks.md, delete the other copies and their wiring in `.claude/settings.json`, `.codex/hooks.json`, `.agents/hooks.json`, slim `scripts/test-hooks.sh`, update hangar's `docs/hooks.md`. The config applies only once pushed (merge-base rule), so push the config before removing the wiring, or the gates are off in between. Then drop `semgrep-guard.sh`.
   - Not done yet: the Pi gate keys on the working copy of `agent-harness.json` and does not run `placeholder-guard`; a gate for a second repo edited through `--add-dir` in hangar's `auto-fix.sh` / `grype-scan.sh` (`echo '{"cwd": "<repo>"}' | bash hooks/global-hook.sh claude stop` after the agent ends); the hook timeouts of Codex and agy are unmeasured (Claude Code accepts at least 1500 s).
2. **Smaller items.**
   - The typecheck in `scripts/test_ts_units.py` skips without `tsc` (repo `node_modules/.bin` or `PATH`); install it on each host, e.g. `npm i --no-save --no-package-lock typescript@5`.
   - `polish-input` pads its entry with a fixed 1: Pi 1.10 does not pass `outputPad` to entry renderers.
   - `harness-gates.ts` treats a semgrep-runner timeout (90 s) like "semgrep did not run" and does not block; tell a timeout apart from an outage, and kill the runner's process group.
3. **Legacy pi-workflow / agent-skills-setup code** (about 15 places, e.g. `migrate-from-pi-workflow.sh`, fallbacks in `host_sync/`, `lib/lib.sh`, `kiro-gateway.sh`). This host meets all four conditions as of 2026-12-19. Remove only after every host shows: `~/.pi/agent/.legacy-runtime-migrated` exists, `agent-cred list` has no legacy entries, shell rc files have no `pi-workflow` lines, and `~/Project/pi-workflow` is gone.
