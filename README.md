# pi-workflow

A portable **Pi package** (no Pi fork required) that brings a lean, model-agnostic multi-agent workflow to any macOS or Linux host.

## What's Inside

- **Extensions (`extensions/`)**
  - `global-rules.ts` — Auto-loads `templates/AGENTS.md` via `systemPromptOptions.sections` when no `~/.pi/agent/AGENTS.md` (or `CLAUDE.md`) exists, so a bare `pi install git:...` works on any new host with zero symlinks and zero double-injection. Set `PI_WORKFLOW_DISABLE_RULES=1` to opt out.
  - `kiro-provider.ts` — Dynamically registers `kiro-claude` from `catalog.json` via `pi.registerProvider()` (auto-detecting macOS Keychain, Linux `secret-tool`, or `$KIRO_PROXY_KEY`), so `/reload` picks up model, context-window, and pricing updates with zero `models.json` drift. Set `PI_WORKFLOW_DISABLE_KIRO_PROVIDER=1` to opt out.
  - `host-sync.ts` — Declarative, idempotent host reconciler driven by `host-config.json` + `catalog.json` + `scripts/host_sync/`. On Pi startup/reload, hashes `host-config.json` and `catalog.json` against `~/.pi/agent/pi-workflow-sync-state.json`; when updated (after `git pull` or `pi update --extensions`), automatically prunes stale managed `models.json` overrides, updates `~/.pi/agent/workflow-env.sh` + a single fenced source line in `~/.zshrc`/`~/.bashrc`, and reconciles installed CLI Langfuse sync hooks (`claude`, `codex`, `agy`). Also exposes `/workflow-sync [status|check|apply|pull]`. Set `PI_WORKFLOW_DISABLE_AUTO_SYNC=1` to opt out.
  - `polish-input.ts` — Rewrites single-line prompts into natural English and renders `[polish] ...` durably in the transcript without entering LLM context. Supports `/polish [status|on|off|replace|display|model|test]`.
  - `work-context.ts` — Source-agnostic work item & phase tracker (`/work [status|<ref>|phase <p>|clear]`) supporting Slack, Jira, GitHub, Linear, git branches, or `PI_WORK_ID` / `PI_WORK_SOURCE` env vars. Auto-updates phase on `/intake`, `/plan`, `/tdd`, `/review`.
  - `subagent/` — Multi-model subagents (`single`, `parallel`, `chain`) with bundled roles, user/project overrides, comma-separated model fallback lists, and `/agents` inspection.
  - `goal-loop.ts` — Provider-agnostic autonomous loop (`/loop [--max N] [--verify "cmd"] <task>`) that works across `kiro-claude`, `kiro-codex`, `antigravity`, and any other Pi provider, auto-scoring `--verify` pass/fail into Langfuse.
  - `harness-gates.ts` — Mechanically runs `agent-harness.json` `verify` commands and shell syntax checks on `agent_before_settle` (`/gates [status|on|off|run]`), auto-scoring gate pass/fail into Langfuse.
  - `outside-agent.ts` — `outside_agent` tool + `/outside [status|delegate|review|investigate <prompt>]`. Runs outside agents (official `agy` CLI, claude, codex, kiro) via bundled `scripts/outside-agent.sh` reading `catalog.json` (override with `OUTSIDE_AGENT_SH`). Features LRU rotation across healthy non-caller agents, cross-family ordering for `review`/`investigate`, `--agent <name>` pinning, and a `>= 1200s` timeout floor across all purposes. No OAuth reuse, so no Antigravity ToS risk. Disable with `PI_WORKFLOW_DISABLE_OUTSIDE=1`.
  - `langfuse-trace.ts` — Zero-dependency Langfuse exporter (traces tagged with `work_id`, `work_source`, `phase`, per-turn token/cache usage, tool spans, nested subagents, automatic gate scores, and deterministic efficiency scores: `turns_per_trace`, `tool_calls_per_trace`, `tool_success_rate`, `cache_hit_rate`; `/langfuse [status|ping|reload|score]`). Works identically with local Langfuse v2 (`http://localhost:3000`) and remote Langfuse v3 (`https://langfuse.example.com`).
- **Lean 4-Step Workflow Prompts (`prompts/`)**
  1. `/intake <ref, URL, or topic>` — `scout` subagent gathers context from any source (Slack, Jira, GitHub, Confluence, Apidog, or pasted spec) + repo scan into a compact brief.
  2. `/plan [focus]` — `planner` subagent (stronger model, read-only) produces Design + TDD Test Plan.
  3. `/tdd [task]` — Single focused `tdd-worker` subagent implements RED → GREEN → REFACTOR in an isolated context.
  4. `/review [base-ref]` — Runs `reviewer-claude` and `reviewer-codex` **in parallel** for two independent cross-model reviews.
- **Bundled Subagent Roles (`agents/`)**
  - `scout.md`, `planner.md`, `tdd-worker.md`, `reviewer-claude.md`, `reviewer-codex.md`
  - Override any role globally in `~/.pi/agent/agents/<name>.md` or per-repo in `.pi/agents/<name>.md`.
- **Profile-Scoped Skills (`skills/`)** — load only what each host needs (stored per host in `~/.pi/agent/host-local.json`, never overwritten by `git pull`):
  - `common` (always loaded): `agent-native`, `polish-input`, `tmux-yank`
  - `work` (opt-in via `/workflow-sync profile work` or `--profile work`): `jira`, `apidog`, `confluence-tree`, `cve-audit`, `sre-migration`
  - `private` (opt-in via `/workflow-sync profile private` or `--profile private`): `ups`, plus pinned external `obsidianmd/obsidian-skills`
  - Combine profiles (`--profile work,private`) or turn off extras (`/workflow-sync profile off`); Pi loads active profile skill directories dynamically via `resources_discover`.

## Quick Start on Any Host (macOS / Linux)

```bash
# 1. Install Pi (if not installed)
curl -fsSL https://pi.dev/install.sh | sh

# 2. Local development install (or use git:github.com/<user>/pi-workflow after pushing)
bash scripts/setup-host.sh

# Optional: also symlink templates/AGENTS.md (lean Pi-native engineering rules) -> ~/.pi/agent/AGENTS.md
bash scripts/setup-host.sh --with-rules
```

Or without `kiro-gateway` models:
```bash
pi install git:github.com/<user>/pi-workflow
```

Update on any host anytime (just sync + restart Pi or `/reload` — no manual re-config):
```bash
# If installed via `pi install git:...`:
pi update --extensions

# If installed from a local git clone:
git pull && python3 scripts/sync-host.py --apply

# Or from inside Pi:
/workflow-sync pull
```
Whenever `host-config.json` or `catalog.json` changes, `extensions/host-sync.ts` also auto-applies updates on the next Pi startup.

## Local Langfuse Container & Switching to Remote

Start a lightweight local Langfuse v2 stack (`langfuse-web` + `postgres:16-alpine` on `127.0.0.1:3000`) with auto-seeded project & API keys written to `~/.pi/agent/langfuse.env`:

```bash
bash scripts/langfuse-up.sh
# Stop later:
bash scripts/langfuse-up.sh --down
```

To switch to your remote Langfuse server (e.g. `https://langfuse.example.com`) once it is ready, edit `~/.pi/agent/langfuse.env` with the remote `LANGFUSE_HOST` and keys, then run `/langfuse reload` and `/langfuse ping` inside Pi — no restart or code changes needed.

To also export outside CLI sessions (Claude Code, Codex CLI, and `agy`) into Langfuse idempotently with `turns_per_trace`, `tool_calls_per_trace`, `tool_success_rate`, and `cache_hit_rate` scores, run `python3 scripts/sync-cli-sessions.py` (or `--hook-bg claude|codex|agy` from a CLI Stop hook). `kiro-gateway` skips `pi,claude-cli,codex` by default (`LANGFUSE_SKIP_CLIENTS`) so proxy traces never double-count synced CLI spend.

## Integrating with `agent-native`

For heavy, crash-resumable, or unattended multi-agent pipelines (`Plan → Implement → Verify → Review`), delegate one-way from Pi to [`agent-native`](../agent-native) while sharing `pi-workflow/catalog.json` and local Langfuse:

- Generate `agent-native`'s roster from `catalog.json`: `python3 ../agent-native/scripts/generate-agents-config.py --backend kiro --out /tmp/agents-kiro.json`
- Export `agent-native` run bundles into Langfuse: `python3 ../agent-native/scripts/eval/export-langfuse.py <bundle-dir> --push`
- Full walkthrough: [`agent-native/docs/use-cases.md`](../agent-native/docs/use-cases.md#7-integrating-with-pi-workflow--langfuse)

## Notes

- **Zero hardcoded secrets:** `scripts/sync-host.py` (called by `setup-host.sh` and `host-sync.ts`) writes `~/.pi/agent/models.json` using macOS Keychain (`!security ...`), Linux `secret-tool`, or `$KIRO_PROXY_KEY`, and never touches `~/.pi/agent/langfuse.env` or `~/.pi/agent/auth.json`.
- **Idempotent host sync:** CLI hook sync only upserts managed entries for CLIs already present on the host, preserving all other hooks; shell rc sync writes one `# >>> pi-workflow env >>>` fence sourcing `~/.pi/agent/workflow-env.sh` with `${VAR:-default}` so explicit user overrides win.
- **Subagents skip `polish-input`:** Child `pi` processes spawned by `subagent` automatically set `POLISH_DISABLE=1`.
