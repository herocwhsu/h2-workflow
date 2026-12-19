# Open work

Handover list for the next session. Remove an item when it is done.

## Waiting on someone else

- **hangar**: branch `docs/hooks-shared-note` (worktree `../hangar-wt/docs-hooks-note`, commit `41a3b10`) updates `docs/hooks.md` for the semgrep move. Merge into `main` once the other hangar session is finished; it was kept off `main` because that session had uncommitted work there.
- **firstdigital-zen**: two files are staged (`.agents/rules/acoustic-invariants.md`, `scripts/archive/diagnostics/consult_outside_claude.py`) pointing `outside-agent.sh` at the h2-workflow install. Its pre-commit hook needs rendered audio, so the commit is left to the other account. Also stale there: Invariant 7 (a 24-hour budget from 2026-10-23) and the archived script's `--timeout 180` (the minimum is now 1200).

## Check after the Pi restart

- `/agents` lists each role's model, the host-models cache and usage limits, and no `kiro-claude` on a host without the Kiro key.
- Reviewer problems seen on this host, not yet investigated:
  - `reviewer-edge` (subagent on `antigravity/gemini-4-neon`) twice returned an empty answer.
  - `outside_agent` reviews on `agy:gemini` with `allowExec` stopped on `tool refused` (see `~/.pi/agent/state/outside-agent-runs.jsonl`).

## Next improvements (ranked)

1. **B5, a real typecheck.** Five `tsc --noEmit` errors remain: four from pi-ai `StringEnum` inside `Type.Optional` (`outside-agent.ts` ~222/224, `subagent/index.ts` agentScope) and `polish-input.ts:320` `outputPad` (the padding setting is ignored). Fix them, then have `scripts/test_ts_units.py` run `tsc` against Pi's installed `node_modules` (skip when `tsc` is missing) so the next Pi API change fails loudly. Temporary setup used so far: `npm i --no-save --no-package-lock typescript@5 @types/node` plus symlinks from `~/.pi/agent/install/releases/<ver>/node_modules/{@earendil-works/*,typebox}` into `node_modules/`.
2. **C8, Langfuse redaction under test.** `extensions/langfuse-trace.ts` lines ~81–465 are pure helpers (redaction, OTLP payload, spool pruning); move them to `extensions/lib/` with `node --test` tests. Redaction is security-relevant and untested.
3. **C9, subagent internals.** Move model resolution and result classification out of `extensions/subagent/index.ts`, merge the three near-identical render blocks, and kill the child's process group on abort (today grandchild `bash` processes can outlive it).
4. **Python structure.** Split `scripts/outside_agent.py` (~1,550 lines) into a package with a thin CLI; split `scripts/cli_sync/parsers.py` by provider; merge duplicated helpers (atomic writes ×6, two without fsync; agent-dir lookup ×11; copy-pasted `polish/` bootstrap); replace silent `except Exception` in `cli_sync` and `polish_engine`.
5. **C11, shared hooks.** hangar and atelier `.claude/hooks` copies differ only in their config blocks. Promote `verify-gate`, `placeholder-guard`, `checkov-guard` and the secret-scan OSV config to h2-workflow, configured from `agent-harness.json` like `semgrep`. First step: a `semgrep.include` path filter so hangar can drop its own `semgrep-guard.sh`.
6. **Smaller items.**
   - Split `README.md` (quick start plus `docs/`).
   - hangar and atelier `AGENTS.md` cite exceptions to a commit rule the global rules no longer have.
   - `sync-host.py --doctor` for missing gitleaks, semgrep, shellcheck and sandbox support.
   - Test suite speed (~70 s; live semgrep, sandbox and credstore subprocesses).
   - In parallel mode a retried task briefly shows `failed`.
7. **Legacy pi-workflow / agent-skills-setup code** (about 15 places, e.g. `migrate-from-pi-workflow.sh`, fallbacks in `host_sync/`, `lib/lib.sh`, `kiro-gateway.sh`). Remove only after every host shows: `~/.pi/agent/.legacy-runtime-migrated` exists, `agent-cred list` has no legacy entries, shell rc files have no `pi-workflow` lines, and `~/Project/pi-workflow` is gone.
