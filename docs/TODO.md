# Open work

Handover list for the next session. Remove an item when it is done.

## Waiting on someone else

- **hangar**: branch `docs/hooks-shared-note` (worktree `../hangar-wt/docs-hooks-note`, rebased on `origin/main`) updates `docs/hooks.md` for the semgrep move and restates the commit format in `AGENTS.md`. Push to `main` per hangar's `docs/sessions.md` when approved.
- **atelier**: branch `docs/commit-format` (worktree `../atelier-wt/docs-commit-format`) restates the commit format in `AGENTS.md`. Push when approved.
- **firstdigital-zen**: two files are staged (`.agents/rules/acoustic-invariants.md`, `scripts/archive/diagnostics/consult_outside_claude.py`) pointing `outside-agent.sh` at the h2-workflow install. Its pre-commit hook needs rendered audio, so the commit is left to the other account. Also stale there: Invariant 7 (a 24-hour budget from 2026-10-23) and the archived script's `--timeout 180` (the minimum is now 1200).

## Check after the Pi restart

- `/agents` lists each role's model, the host-models cache and usage limits, and no `kiro-claude` on a host without the Kiro key.
- Reviewer problems fixed in code — run a live smoke check after the Pi restart, then remove:
  - `reviewer-edge` (subagent on `antigravity/gemini-4-neon`) empty answer once in a parallel pair on 2026-12-19: fixed in `6e10286` (joins multi-part output and retries empty final output on read-only agents).
  - `outside_agent` reviews on `agy:gemini` with `allowExec` stopped on `tool refused`: fixed in `014ad59` (RE2 `(?s)^.*$` multiline allowlist and `agy`-scoped `rc == 0` stderr denial check).

## Next improvements (ranked)

0. **Model routing rollout** (Phases 1–6 done, see [model-routing-plan.md](model-routing-plan.md)):
   - Other hosts: run the installed copy's `scripts/update-all.sh`, then `outside-agent.sh init --migrate`; check `sync-host.py --doctor` (and optionally set `"transport": "sse"` in `~/.pi/agent/settings.json` to capture live Pi Codex quota headers).
   - The kiro host: set `"kiroGateway": {"mode": "local"}` in its `host-local.json` (the state-file fallback also works).
   - Claude quota now uses Anthropic server response headers captured by Pi (`quota-observed-claude-sub.json`); the local estimate (`quotaPolicy.estimates.claude-sub.weeklyBudgetUsd` 290, optional `quota.claude-sub.calibration`) is only used as a fallback when no fresh server header is present.
   - After about a week of startup warnings, decide whether the main session should switch model automatically.
1. **Shared hooks, remaining gaps** (the cut-over of hangar and atelier is done, see [hooks.md](hooks.md)):
   - **hangar `grype-scan.sh` (done, merged 2026-12-20):** the agent only commits; the job checks a fresh clone of the committed HEAD with a pre-run copy of these hooks and pushes (`scripts/jobs/gated-push-lib.sh`). Watch the first real run (07:30): the ntfy report ends with a "Shipping:" block; a held commit is a patch under `~/hangar-logs/agent-patches`. Known limits: the agent can still read the job's secret files and `curl` anywhere, and a held run repeats daily.
   - Codex and agy hook timeouts are unmeasured (Claude Code accepts at least 1500 s); `GLOBAL_STOP_TIMEOUT` is 300 for all three. (`codex` 0.180.0 is installed and logged in on this host since 2026-12-26, so Codex can be measured here.)
2. **Smaller items.**
   - **Node 24 and `tsc` on every host.** `--doctor` flags Node older than 24 and a missing `tsc`. This host is done (Node 26, `tsc` 5.9.3, `python3 scripts/run-tests.py --strict` passes; CI `.github/workflows/test.yml` runs the full strict suite on `ubuntu-latest` and macOS sandbox/bash 3.2 tests on `macos-15-intel`). On each other host: upgrade Node, install `typescript@5`, restart Pi.
   - `polish-input` pads its entry with a fixed 1: Pi 1.10 does not pass `outputPad` to entry renderers.
3. **Legacy pi-workflow / agent-skills-setup code** (about 15 places, e.g. `migrate-from-pi-workflow.sh`, fallbacks in `host_sync/`, `lib/lib.sh`, `kiro-gateway.sh`). This host meets all four conditions as of 2026-12-19. Remove only after every host shows: `~/.pi/agent/.legacy-runtime-migrated` exists, `agent-cred list` has no legacy entries, shell rc files have no `pi-workflow` lines, and `~/Project/pi-workflow` is gone.
