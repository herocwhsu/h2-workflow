# h2-workflow

A portable **Pi package** (no Pi fork required) that brings a lean, model-agnostic multi-agent workflow to any macOS or Linux host.

## What's Inside

- **Extensions (`extensions/`)**
  - `global-rules.ts` — Auto-loads `templates/AGENTS.md` via `systemPromptOptions.sections` when no `~/.pi/agent/AGENTS.md` (or `CLAUDE.md`) exists, so a bare `pi install git:...` works on any new host with zero symlinks and zero double-injection. Set `H2_WORKFLOW_DISABLE_RULES=1` to opt out.
  - `kiro-provider.ts` — Dynamically registers `kiro-claude` from `catalog.json` via `pi.registerProvider()` (reading the proxy key through `agent-cred`, or `$KIRO_PROXY_KEY` on hosts with no credential store), so `/reload` picks up model, context-window, and pricing updates with zero `models.json` drift. Set `H2_WORKFLOW_DISABLE_KIRO_PROVIDER=1` to opt out.
  - `host-sync.ts` — Declarative, idempotent host reconciler driven by `host-config.json` + `catalog.json` + `scripts/host_sync/`. On Pi startup/reload, hashes `host-config.json` and `catalog.json` against `~/.pi/agent/h2-workflow-sync-state.json`; when updated (after `git pull` or `pi update --extensions`), automatically prunes stale managed `models.json` overrides, updates `~/.pi/agent/workflow-env.sh` + a single fenced source line in `~/.zshrc`/`~/.bashrc`, and reconciles installed CLI Langfuse sync hooks (`claude`, `codex`, `agy`). Also exposes `/workflow-sync [status|check|apply|pull]`. Set `H2_WORKFLOW_DISABLE_AUTO_SYNC=1` to opt out.
  - `polish-input.ts` — Rewrites single-line prompts into natural English and renders `[polish] ...` durably in the transcript without entering LLM context. Supports `/polish [status|on|off|replace|display|model|test]`.
  - `work-context.ts` — Source-agnostic work item & phase tracker (`/work [status|<ref>|phase <p>|clear]`) supporting Slack, Jira, GitHub, Linear, git branches, or `PI_WORK_ID` / `PI_WORK_SOURCE` env vars. Auto-updates phase on `/intake`, `/plan`, `/tdd`, `/review`.
  - `subagent/` — Multi-model subagents (`single`, `parallel`, `chain`) with bundled roles, user/project overrides, and `/agents` inspection. Models are allocated from what this host can run (see [Subagent models and usage limits](docs/subagents.md#subagent-models-and-usage-limits)).
  - `goal-loop.ts` — Provider-agnostic autonomous loop (`/loop [--max N] [--verify "cmd"] <task>`) that works across `kiro-claude`, `antigravity`, and any other Pi provider, auto-scoring `--verify` pass/fail into Langfuse.
  - `harness-gates.ts` — Mechanically runs `agent-harness.json` `verify` commands and shell syntax checks on `agent_before_settle` (`/gates [status|on|off|run]`), auto-scoring gate pass/fail into Langfuse.
  - `outside-agent.ts` — `outside_agent` tool + `/outside [status|delegate|review|investigate <prompt>]`. Runs outside agents through bundled `scripts/outside-agent.sh` (models derived from `catalog.json` `subagentTiers` with optional `outsideAgents` pins; override the script with `OUTSIDE_AGENT_SH`). Agents are named `<runner>:<family>`; see [Outside agents](docs/outside-agents.md). No OAuth reuse, so no Antigravity ToS risk. Disable with `H2_WORKFLOW_DISABLE_OUTSIDE=1`.
  - `langfuse-trace.ts` — Zero-dependency Langfuse exporter (every trace tagged `harness:pi`, plus `work_id`, `work_source`, `phase`, per-turn token/cache usage, tool spans, nested subagents, automatic gate scores, and deterministic efficiency scores: `turns_per_trace`, `tool_calls_per_trace`, `tool_success_rate`, `cache_hit_rate`; `/langfuse [status|ping|reload|on|off|capture|switch|score]`; opt-in `LANGFUSE_API_MODE=otel` sends OTLP/HTTP to `/api/public/otel/v1/traces`, and failed batches are spooled to `~/.pi/agent/langfuse-spool/<host>/` and re-sent on the next flush). Works identically with local Langfuse v2 (`http://localhost:3000`) and remote Langfuse v3 (`https://langfuse.example.com`).
- **Lean 4-Step Workflow Prompts (`prompts/`)**
  1. `/intake <ref, URL, or topic>` — `scout` subagent gathers context from any source (Slack, Jira, GitHub, Confluence, Apidog, or pasted spec) + repo scan into a compact brief.
  2. `/plan [focus]` — `planner` subagent (stronger model, read-only) produces Design + TDD Test Plan.
  3. `/tdd [task]` — Single focused `tdd-worker` subagent implements RED → GREEN → REFACTOR in an isolated context.
  4. `/review [base-ref]` — Runs `reviewer-spec` (spec/logic) and `reviewer-edge` (edge cases/security) **in parallel**; both are `crossFamily: true`, so they land on different model families when the host has more than one, and each result header shows the model and family that ran.
- **Bundled Subagent Roles (`agents/`)**
  - `scout.md`, `planner.md`, `tdd-worker.md`, `reviewer-spec.md`, `reviewer-edge.md` (the old names `reviewer-claude` / `reviewer-codex` still resolve to them)
  - Override any role globally in `~/.pi/agent/agents/<name>.md` or per-repo in `.pi/agents/<name>.md`.
- **Profile-Scoped Skills (`skills/`)** — load only what each host needs (stored per host in `~/.pi/agent/host-local.json`, never overwritten by `git pull`):
  - `common` (always loaded): `agent-native`, `polish-input`, `tmux-yank`
  - `work` (opt-in via `/workflow-sync profile work` or `--profile work`): `jira`, `apidog`, `confluence-tree`, `cve-audit`, `sre-migration`
  - `private` (opt-in via `/workflow-sync profile private` or `--profile private`): `ups`, plus pinned external `obsidianmd/obsidian-skills` and `obra/superpowers`
  - `infra` (opt-in via `/workflow-sync profile infra` or `--profile infra`): pinned external `kubernetes-skill` (LukasNiessen/kubernetes-skill), `promql`, `prometheus`, `loki`, `alerting-irm` (grafana/skills) and `cloudflare-one` (cloudflare/skills); for Kubernetes/observability repos such as hangar
  - Combine profiles (`--profile work,private`) or turn off extras (`/workflow-sync profile off`); Pi loads active profile skill directories dynamically via `resources_discover`.

## Quick Start on Any Host (macOS / Linux)

Node 24 or newer is required (default it with `volta install node@24`, `nvm alias default 24` or your package manager): the extensions use regex modifiers that Node 22 rejects, and `langfuse-trace.ts` fails to load there.

Recommended git-package install (works identically on every host):

```bash
# 1. Install Pi (if not installed)
curl -fsSL https://pi.dev/install.sh | sh

# 2. Install h2-workflow as a Pi git package
pi install git:github.com/herocwhsu/h2-workflow

# 3. Sync host files, CLI hooks, runtime venv, declared packages, and optional skill profiles
W="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/git/github.com/herocwhsu/h2-workflow"
python3 "$W/scripts/sync-host.py" --apply          # add --profile work,private,infra and/or --with-rules as needed

# 4. Detect usable outside agents (writes host-local.json) and check optional tools
bash "$W/scripts/outside-agent.sh" init
python3 "$W/scripts/sync-host.py" --doctor
```

To authorize external reviews for a repository, configure `outsideAgentScopes` in `~/.pi/agent/host-local.json` (required; `outside-agent.sh run` fails closed without a matching entry — see [Outside agents](docs/outside-agents.md#per-repo-scopes-outsideagentscopes)).

Open a new shell (or source your shell rc), start `pi` (or run `/reload`), and verify with `/model` and `/agents`.

If you are intentionally installing from a local git clone instead of the git package, run `bash scripts/setup-host.sh` (add `--profile ...` or `--with-rules` as needed), then `bash scripts/outside-agent.sh init`.

For per-host options (`kiroGateway.mode`, Pi `"transport": "sse"` for Codex quota headers), credentials, migration, and uninstall, see [Host setup](docs/host-setup.md).

## Update

Run updates from the **installed** h2-workflow copy, not from a separate development checkout (implicit `sync-host.py --apply` exits 2 from a non-installed checkout):

```bash
W="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/git/github.com/herocwhsu/h2-workflow"

# One command for everything (pull, host sync, Pi packages, and kiro-gateway / kiro-acp when enabled):
bash "$W/scripts/update-all.sh"                   # each step runs even if one fails; exit 1 if any failed
bash "$W/scripts/update-all.sh" --bump-external   # first move pinned external skills to upstream HEAD (edits host-config.json; review the diff)
bash "$W/scripts/update-all.sh" --pi              # also update pi itself and model catalogs
bash "$W/scripts/update-all.sh" --clis            # also run `update` on claude, codex, agy and kiro-cli, then re-run the permission tests
bash "$W/scripts/update-all.sh" --check           # preview only: host-sync changes plus a current vs latest version table for pi, its npm packages, claude, codex, agy and kiro-cli
```

After updating, run `/reload` inside Pi (or restart `pi`). Older hosts still using `outside-agents.conf` can migrate once without re-probing via `bash "$W/scripts/outside-agent.sh" init --migrate`, and must configure `outsideAgentScopes` in `~/.pi/agent/host-local.json` for repositories where `outside-agent.sh run` is permitted (see [Outside agents](docs/outside-agents.md#per-repo-scopes-outsideagentscopes)). You can also pull and sync from inside Pi with `/workflow-sync pull`.

The CLIs are only upgraded with `--clis`, because the outside-agent permission and sandbox behavior was verified against specific versions; the run ends with `test_outside_agent_permissions` and `test_outside_agent_sandbox`, and their failure makes the run exit 1. The permission tests detect which of `claude`, `codex`, `agy` and `kiro-cli` are installed on the host, check that each one's `--help` still lists every flag h2-workflow passes it, and skip the CLIs that are absent. They need no extra Python packages.

External skills stay pinned to a commit, so a plain update never pulls unreviewed upstream changes; `--bump-external` is the explicit opt-in. Pi packages declared in `host-config.json` are only installed by `sync-host.py` when missing; upgrades come from `pi update --extensions`, which `update-all.sh` runs.

Whenever `host-config.json` or `catalog.json` changes, `extensions/host-sync.ts` also auto-applies updates on the next Pi startup.

`python3 "$W/scripts/sync-host.py" --doctor` lists the optional tools the hooks and agents use (gitleaks, osv-scanner, semgrep, shellcheck, node 24+, tsc, the macOS sandbox), what each one is needed for, and exits 1 if any is missing.

Run the full test suite locally with `python3 scripts/run-tests.py --strict` (or `H2_STRICT_TESTS=1`), which fails if `node`, `tsc`, or Pi's `node_modules` are missing while still allowing platform-specific skips. Locally it defaults to `max(2, cpu_count - 2)` workers at `nice 10` so co-hosted VMs/editors keep CPU headroom (CI defaults to full `cpu_count` at `nice 0`). Each host can set its own cap in `~/.pi/agent/host-local.json` under `"tests": {"maxWorkers": 3, "nice": 10}` or override one-off runs with `H2_TEST_WORKERS` / `H2_TEST_NICE`. CI runs the full strict suite on `ubuntu-latest` (with `gitleaks`, `semgrep`, `typescript`, and Pi installed) plus macOS Seatbelt sandbox and `/bin/bash` 3.2 tests on `macos-15-intel` via `.github/workflows/test.yml` (skipping docs-only changes).

## Documentation

- [Host setup, credentials and uninstall](docs/host-setup.md)
- [Per-repo `agent-harness.json`](docs/agent-harness.md): verify commands, skills, Semgrep scope
- [Shared hooks](docs/hooks.md): what runs where, per-repo settings, inherit and override
- [Subagents](docs/subagents.md): model allocation, usage limits, the read-only sandbox
- [Outside agents](docs/outside-agents.md): runners, what each purpose may do, ordering, sandbox flow
- [Kiro gateways](docs/kiro-gateways.md): install, update, uninstall
- [Langfuse](docs/langfuse.md): local container, remote switch, trace sources, `agent-native`
- [Open work](docs/TODO.md)
