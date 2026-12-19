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

1. **C11, shared hooks.** hangar and atelier `.claude/hooks` copies differ only in their config blocks. Promote `verify-gate`, `placeholder-guard`, `checkov-guard` and the secret-scan OSV config to h2-workflow, configured from `agent-harness.json` like `semgrep`. Done: `semgrep.include` (gitignore-style, same as semgrep's flags), so hangar can set `"include": ["services/**/*.yaml", "services/**/*.yml", "network/**/*.yaml", "network/**/*.yml", "cluster/**/*.yaml", "cluster/**/*.yml", "**/*.sh"]` with `"rulesets": ["p/security-audit", "p/kubernetes", "p/secrets"]` and drop `semgrep-guard.sh`. Open: the config schema for the other hooks and how hangar/atelier wire them (global Stop hook vs. their own settings), a design decision.
2. **Smaller items.**
   - The typecheck in `scripts/test_ts_units.py` skips without `tsc` (repo `node_modules/.bin` or `PATH`); install it on each host, e.g. `npm i --no-save --no-package-lock typescript@5`.
   - `polish-input` pads its entry with a fixed 1: Pi 1.10 does not pass `outputPad` to entry renderers.
   - `harness-gates.ts` treats a semgrep-runner timeout (90 s) like "semgrep did not run" and does not block; tell a timeout apart from an outage, and kill the runner's process group.
3. **Legacy pi-workflow / agent-skills-setup code** (about 15 places, e.g. `migrate-from-pi-workflow.sh`, fallbacks in `host_sync/`, `lib/lib.sh`, `kiro-gateway.sh`). This host (macmini) meets all four conditions as of 2026-12-19. Remove only after every host shows: `~/.pi/agent/.legacy-runtime-migrated` exists, `agent-cred list` has no legacy entries, shell rc files have no `pi-workflow` lines, and `~/Project/pi-workflow` is gone.
