# h2-workflow

A portable **Pi package** (no Pi fork required) that brings a lean, model-agnostic multi-agent workflow to any macOS or Linux host.

## What's Inside

- **Extensions (`extensions/`)**
  - `global-rules.ts` — Auto-loads `templates/AGENTS.md` via `systemPromptOptions.sections` when no `~/.pi/agent/AGENTS.md` (or `CLAUDE.md`) exists, so a bare `pi install git:...` works on any new host with zero symlinks and zero double-injection. Set `H2_WORKFLOW_DISABLE_RULES=1` to opt out.
  - `kiro-provider.ts` — Dynamically registers `kiro-claude` from `catalog.json` via `pi.registerProvider()` (reading the proxy key through `agent-cred`, or `$KIRO_PROXY_KEY` on hosts with no credential store), so `/reload` picks up model, context-window, and pricing updates with zero `models.json` drift. Set `H2_WORKFLOW_DISABLE_KIRO_PROVIDER=1` to opt out.
  - `host-sync.ts` — Declarative, idempotent host reconciler driven by `host-config.json` + `catalog.json` + `scripts/host_sync/`. On Pi startup/reload, hashes `host-config.json` and `catalog.json` against `~/.pi/agent/h2-workflow-sync-state.json`; when updated (after `git pull` or `pi update --extensions`), automatically prunes stale managed `models.json` overrides, updates `~/.pi/agent/workflow-env.sh` + a single fenced source line in `~/.zshrc`/`~/.bashrc`, and reconciles installed CLI Langfuse sync hooks (`claude`, `codex`, `agy`). Also exposes `/workflow-sync [status|check|apply|pull]`. Set `H2_WORKFLOW_DISABLE_AUTO_SYNC=1` to opt out.
  - `polish-input.ts` — Rewrites single-line prompts into natural English and renders `[polish] ...` durably in the transcript without entering LLM context. Supports `/polish [status|on|off|replace|display|model|test]`.
  - `work-context.ts` — Source-agnostic work item & phase tracker (`/work [status|<ref>|phase <p>|clear]`) supporting Slack, Jira, GitHub, Linear, git branches, or `PI_WORK_ID` / `PI_WORK_SOURCE` env vars. Auto-updates phase on `/intake`, `/plan`, `/tdd`, `/review`.
  - `subagent/` — Multi-model subagents (`single`, `parallel`, `chain`) with bundled roles, user/project overrides, and `/agents` inspection. Models are allocated from what this host can run (see [Subagent models and usage limits](#subagent-models-and-usage-limits)).
  - `goal-loop.ts` — Provider-agnostic autonomous loop (`/loop [--max N] [--verify "cmd"] <task>`) that works across `kiro-claude`, `antigravity`, and any other Pi provider, auto-scoring `--verify` pass/fail into Langfuse.
  - `harness-gates.ts` — Mechanically runs `agent-harness.json` `verify` commands and shell syntax checks on `agent_before_settle` (`/gates [status|on|off|run]`), auto-scoring gate pass/fail into Langfuse.
  - `outside-agent.ts` — `outside_agent` tool + `/outside [status|delegate|review|investigate <prompt>]`. Runs outside agents through bundled `scripts/outside-agent.sh` (models from `catalog.json` `outsideAgents`; override the script with `OUTSIDE_AGENT_SH`). Agents are named `<runner>:<family>`; see [Outside agents](#outside-agents). No OAuth reuse, so no Antigravity ToS risk. Disable with `H2_WORKFLOW_DISABLE_OUTSIDE=1`.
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

```bash
# 1. Install Pi (if not installed)
curl -fsSL https://pi.dev/install.sh | sh

# 2. Local development install (or use git:github.com/<user>/h2-workflow after pushing)
bash scripts/setup-host.sh

# Optional: also symlink templates/AGENTS.md (lean Pi-native engineering rules) -> ~/.pi/agent/AGENTS.md
bash scripts/setup-host.sh --with-rules
```

Or without `kiro-gateway` models:
```bash
pi install git:github.com/<user>/h2-workflow
```

Remove h2-workflow's host changes (shell fence, `workflow-env.sh`, Claude/Codex/agy hooks, managed symlinks, sync state). User-owned files such as `settings.json`, `langfuse.env`, and `host-local.json` are kept and listed:
```bash
bash scripts/setup-host.sh --uninstall --check   # preview
bash scripts/setup-host.sh --uninstall
pi remove <package-spec>                         # drop the Pi package itself
```
Uninstall leaves a tombstone in `h2-workflow-sync-state.json` so Pi's startup auto-sync does not re-apply the host files. To use h2-workflow again, run `bash scripts/setup-host.sh` or `/workflow-sync apply`. Uninstall removes only hooks whose command points into a h2-workflow checkout, only symlinks that point at h2-workflow files, and `workflow-env.sh` only when it carries the h2-workflow header; anything else is kept and reported as a warning (exit code 1).
`setup-host.sh` exits 3 and prints `PARTIAL` when `pi` is not installed, after the host files were already written.

Credentials live under the neutral `common.agents` namespace (macOS Keychain, libsecret or `~/.pi/agent/credentials.json`), never under a repo name, so renaming this repo later needs no migration. Every script reads and writes them through `scripts/credentials/credstore.py`, reached as `~/.pi/agent/bin/agent-cred` (`get|put|delete|list|migrate`; sync-host links it). Reads fall back to the legacy `agent-skills-setup:` namespace only when the new name is not found; writes use the new name only. `agent-cred migrate` (add `--apply`, and `--include-keychain` for Keychain items, which can raise an approval prompt; `--item SLUG:ACCOUNT` for libsecret, which cannot be listed) copies legacy items to the new name and never deletes them. A Keychain secret must be ASCII; newlines and very long values are passed on the command line instead of stdin.

Runtime state lives under `~/.pi/agent` (`config.sh`, `outside-agents.conf`, `credentials.json`, `venv/`). Sync handles the rest of the setup:
- `legacy-runtime` copies `config.sh`, `outside-agents.conf`, `credentials.json` (merged key by key) and `kiro-gateway.state` from a retired `~/.agent-skills-setup` once. It never overwrites or deletes, and it does not run again after a clean pass, so an `agent-cred delete` is not undone by a later sync.
- `runtime-venv` builds `~/.pi/agent/venv` from `requirements-runtime.txt` (the SDKs polish-input needs). It needs network, so it is skipped by Pi's startup auto-sync (`--no-install-packages`) and runs under `setup-host.sh`, `/workflow-sync apply` and `update-all.sh`. Set `H2_WORKFLOW_SKIP_RUNTIME_VENV=1` on offline hosts.
- Outside agents are probed by `bash scripts/outside-agent.sh init`; `setup-host.sh` prints a hint when no `outside-agents.conf` exists.

Update on any host anytime (just sync + restart Pi or `/reload` — no manual re-config):
```bash
# If installed via `pi install git:...`:
pi update --extensions

# If installed from a local git clone:
git pull && python3 scripts/sync-host.py --apply

# Or from inside Pi:
/workflow-sync pull
```
One command for everything (pull, host sync, Pi packages, and kiro-gateway / kiro-acp when installed):
```bash
bash scripts/update-all.sh                   # each step runs even if one fails; exit 1 if any failed
bash scripts/update-all.sh --bump-external   # first move pinned external skills to upstream HEAD (edits host-config.json; review the diff)
bash scripts/update-all.sh --pi              # also update pi itself and model catalogs
bash scripts/update-all.sh --clis            # also run `update` on claude, codex, agy and kiro-cli, then re-run the permission tests
bash scripts/update-all.sh --check           # preview only: host-sync changes plus a current vs latest version table for pi, its npm packages, claude, codex, agy and kiro-cli
```
The CLIs are only upgraded with `--clis`, because the outside-agent permission and sandbox behavior was verified against specific versions; the run ends with `test_outside_agent_permissions` and `test_outside_agent_sandbox`, and their failure makes the run exit 1. The permission tests detect which of `claude`, `codex`, `agy` and `kiro-cli` are installed on the host, check that each one's `--help` still lists every flag h2-workflow passes it, and skip the CLIs that are absent. They need no extra Python packages.

External skills stay pinned to a commit, so a plain update never pulls unreviewed upstream changes; `--bump-external` is the explicit opt-in. Pi packages declared in `host-config.json` are only installed by `sync-host.py` when missing; upgrades come from `pi update --extensions`, which `update-all.sh` runs.

Whenever `host-config.json` or `catalog.json` changes, `extensions/host-sync.ts` also auto-applies updates on the next Pi startup.

`python3 scripts/sync-host.py --doctor` lists the optional tools the hooks and agents use (gitleaks, osv-scanner, semgrep, shellcheck, node, tsc, the macOS sandbox), what each one is needed for, and exits 1 if any is missing.

## Per-repo `agent-harness.json`

Put it at the repo root. Every field is optional:

```json
{
  "schema_version": 1,
  "project": { "name": "atelier" },
  "stack": ["python", "ts", "shell"],
  "skills": ["cve-audit"],
  "semgrep": {
    "extends": ["python", "ts"],
    "rulesets": ["p/python", "p/secrets"],
    "include": ["services/**/*.yaml", "**/*.sh"],
    "exclude": ["tests/fixtures/**"],
    "extraConfig": ".semgrep.local.yml",
    "args": ["--severity", "ERROR"]
  },
  "verify": ["./init.sh"]
}
```

- `verify` — commands the Pi gate (`harness-gates.ts`) runs before settling.
- `skills` — the `work` profile skills Pi loads in this repo; absent or `[]` loads none (`H2_WORKFLOW_WORK_SKILLS=all` overrides).
- `stack` — file types in Semgrep scope: `python`, `ts`, `go`, `rust`, `shell`, `yaml`.
- `semgrep` — when present, `hooks/semgrep-runner.sh` scans the files changed since the merge-base with upstream (plus untracked files), with `--baseline-commit` at that merge-base so only new findings block. `extends` names `templates/semgrep/*.yml` (default: the stacks that have one); `rulesets` adds registry packs (`p/<name>`, `r/<id>`). `include` limits the scan to paths matching one of its globs and `exclude` drops matches, both gitignore-style like semgrep's flags: a pattern without `/` matches at any depth, a matched directory covers everything below it, `**` must be a whole segment; `[...]`, `!` and `./` are rejected. It runs in the Pi gate and in the global Stop hook (`hooks/global-hook.sh`) for Claude, Codex, and agy, unless the repo wires its own `semgrep-guard.sh` or `semgrep-runner.sh`.

`python3 scripts/check-repo-harness.py [repo ...]` (default: the git repos beside this checkout) fails on legacy agent-skills-setup keys, unknown `skills`, a `semgrep` block the runner rejects, and retired `.agent-skills-setup` / `pi-workflow` paths outside history files (`PROGRESS.md`, `CHANGELOG*`, `docs/archive|specs|superpowers/`).

## Subagent models and usage limits

Bundled roles declare a `tier` (`strong` or `fast`) and, for the two reviewers, `crossFamily: true`, not fixed models. `catalog.json` `subagentTiers` lists the model ids of each tier in preference order and `subagentProviderOrder` the providers; a `model:` list in a user or project override still wins. Models matching `subagentLowPriority` (Antigravity's Claude, a small quota) are tried only after every other candidate.

- `~/.pi/agent/state/host-models.json` caches what a fresh `pi --list-models` reports, i.e. what a child pi can actually use. It is re-probed only when missing, when the session's model inventory changes, or when a model turns out not to exist. A key or auth failure marks that model unusable for a day.
- `~/.pi/agent/state/limits.json` holds usage and rate limits for subagents and outside agents alike, written by `scripts/limits.py` (one parser and store, under a lock). When a model or CLI reports a limit, the reset time `n` is parsed from the message (absolute or relative, time zones, epoch), or the quota group's default is used, and it is blocked until `n` plus a random 0–10 minutes. An exhausted quota blocks its whole group (`catalog.json` `quotaGroups`, e.g. Pi's `anthropic` on OAuth and `direct:claude` share `claude-sub`; Antigravity bills Gemini (`antigravity-gemini`, shared with `agy:gemini`) and Claude (`antigravity-claude`) separately); a short burst blocks only that model or agent. Once `until` passes it is eligible again.
- A subagent that hits a limit or an unusable model before making any tool call is retried on the next candidate; one that already made tool calls is not re-run, and its header says `rate-limited until HH:MM; partial work, not re-run`. `529 overloaded` moves to another model without recording a limit.
- `/agents` shows each role's allocation, the cache, and the active limits; `python3 scripts/limits.py status` and `outside-agent.sh status` list them too.
- `outside-agent.sh reset <agent>` clears that agent and its whole quota group, which also frees Pi models on the same plan (e.g. `reset direct:claude` clears `claude-sub`, including Pi's `anthropic` on OAuth); a bare `reset` clears only outside-agent limits.

## Outside agents

Canonical IDs are `<runner>:<family>`. Legacy names still work everywhere (`--agent`, `outside-agents.conf`).

| Runner | Transport | IDs (legacy alias) | Default pool |
|---|---|---|---|
| `kiro-cli` | native `kiro-cli chat --no-interactive`, no daemon | `kiro-cli:claude` (`kiro-claude`), `kiro-cli:gpt` (`kiro-codex`) | yes, tried first |
| `kiro-gw` | `claude`/`codex` CLI through Docker gateway `:7788` | `kiro-gw:claude` (`claude-kiro`), `kiro-gw:gpt` (`codex-kiro`) | yes |
| `kiro-acp` | `claude`/`codex` CLI through ACP bridge `:7789` | `kiro-acp:claude` (`claude-kiro-acp`), `kiro-acp:gpt` (`codex-kiro-acp`) | no, opt-in only |
| `agy` | Antigravity CLI | `agy:gemini` (`agy`) | yes |
| `direct` | official CLI login | `direct:claude` (`claude`), `direct:gpt` (`codex`) | yes, if the CLI is installed |

### Pi subagents

Agent files in `agents/*.md` list `tools:` that Pi enforces. `bash` can write, so an agent that has `bash` and no `edit`/`write` (`scout`, `reviewer-spec`, `reviewer-edge`) is read-only and runs in a sandbox. The `subagent` extension derives that from `tools:`, so a typo in `sandbox:`, a missing field, or a user or project override of the same name cannot switch it off; `sandbox: readonly-repo` only forces it for an agent without `bash`. The agent's `pi` process runs under the same `sandbox-exec` profile as `outside-agent.sh run --allow-exec` (`outside-agent.sh sandbox-profile --cwd <dir>` prints it).

- The profile protects the outermost git repo around `cwd`, so a `cwd` in a nested repo or submodule does not leave the parent writable. It also denies `~/.pi/agent/agents` and `~/.pi/agent/extensions` (or `$PI_CODING_AGENT_DIR`), so a sandboxed agent cannot rewrite an agent definition for the next run.
- On macOS an agent in a sandbox refuses to start outside a git repository.
- Elsewhere there is no sandbox, so the agent runs without `bash` and a warning goes to the run's stderr (visible in the expanded view, not in the model's result).
- The prompt file for `--append-system-prompt` is written outside the repo even if `TMPDIR` points inside it.
- Probed with a real subagent on macOS: `echo x > file` in the repo was denied, a write outside the repo and `git log` succeeded, and the same agent without a sandbox wrote the file. Tests that call `sandbox-exec` cannot run inside the sandbox (it cannot nest), and a test that writes to a directory not ignored by git is denied.
- `planner` has no `bash` and `tdd-worker` edits by design.

### What each purpose may do

| Purpose | Tools | Writes |
|---|---|---|
| `review` | read files, search, `git` read commands | none |
| `review --allow-exec` | adds running commands (tests, scripts, `python`) | none to the repo; scratch directories and git-ignored build dirs are writable; macOS only |
| `investigate` | read, search, run any command | none to the repo (same sandbox); scratch and ignored build dirs are writable |
| `delegate` | same as `review` | none |
| `delegate --allow-edits` | all tools, edits allowed | repo files |

Enforcement differs by runner (probed on macOS, 2026-12-16):
- `review` and `delegate` without edits: `kiro-cli:*` refuses tools outside `--trust-tools`. `kiro-gw:claude` and `direct:claude` run with `--permission-mode default`, so a user `defaultMode: bypassPermissions` in `~/.claude/settings.json` cannot widen the allowlist. `kiro-gw:gpt`, `direct:gpt` and `kiro-acp:gpt` run in codex's `read-only` sandbox. `agy` runs `--mode plan --settings <AGY_REVIEW_ALLOW only>`, which replaces your global `~/.gemini/antigravity-cli/settings.json` allowlist. `agy` enforces that only inside its `trustedWorkspaces`; in any other directory it wrote a file during testing, so the call is refused there.
- `review --allow-exec` and `investigate`: the call runs under `sandbox-exec`. The repo's real path is write-protected, except git-ignored directories. `.env*`, `.git` and git's own directories are denied even inside those (in a linked worktree they live outside the root). This stops shell redirects, `python open(..., 'w')` and file-write tools on every runner. The repo's `git status` is read before and after, including after a timeout, and the result is discarded with an error if it changed or cannot be read. With the sandbox active, a directory that is not a git repository, a repo path containing a double quote, or a root that contains your home directory is refused. `--allow-exec` is also refused without `sandbox-exec` (Linux is not implemented yet) and for `kiro-acp`; `investigate` without it prints a warning and runs unrestricted. codex runs with `danger-full-access` under this sandbox, because its own `workspace-write` sandbox cannot nest inside `sandbox-exec`.
- Not restricted: reads (a reviewer can read `~/.ssh`), the network, and writes outside the repo (`~/.zshrc`, LaunchAgents; `~/.gitconfig`, `~/.config/git`, `.husky/` and `.pi/` are protected because they run code or change agents later). Hard links to tracked files and a project `.pi/agents` planted in a directory above the repo are not covered. Work handed to a daemon (`launchctl submit`, `docker run -v`) is done by an unsandboxed process and can still change the repo.
- `direct:claude` and `direct:gpt` could not be probed (not logged in on the test host); they use the same argv shape as the gateway runners.

Ordering for one call: agents whose quota is limited in `limits.json` are dropped (see [Subagent models and usage limits](#subagent-models-and-usage-limits); `outside-agent.sh reset <agent|quota-group>` clears one). The rest are sorted by, in priority order: caller's own model family last (`review` and `investigate` only), agents with a recent auth failure last, transport tier (`kiro-cli`/`kiro-acp` before `kiro-gw`), then least recently used. Candidates are tried in that order until one succeeds.

```bash
outside-agent.sh run --purpose review --from gemini "..."                         # automatic
outside-agent.sh run --purpose review --from gemini --runner kiro-cli --family gpt "..."
outside-agent.sh run --purpose review --allow-exec --from gemini "..."              # reviewer may run tests, repo write-protected
outside-agent.sh run --purpose review --from gemini --runner kiro-acp "..."        # opt-in, read-only
outside-agent.sh run --purpose delegate --from gemini --agent kiro-cli:claude --allow-edits "..."
outside-agent.sh run --purpose delegate --from gemini --tier better --allow-edits "..." # override normal -> better tier
outside-agent.sh status | init [--force] | reset [agent|group]
```

`outside-agents.conf` is never rewritten by install or update. On a host upgraded from the old names, run `outside-agent.sh init --force` to pick up the `kiro-cli` runner.

```mermaid
flowchart LR
  C[Caller: Pi, Claude, Codex, agy] -->|outside_agent / outside-agent.sh| R{order candidates}
  R -->|tier 0| K[kiro-cli:* native]
  R -->|tier 1| G[kiro-gw:* via :7788 Docker]
  R -->|opt-in, read-only| A[kiro-acp:* via :7789]
  R --> Y[agy:gemini]
  R --> D[direct:*]
  K --> KA[(Kiro backend)]
  G --> KA
  A --> KA
  Pi[Pi /model kiro-claude/*] -->|interactive coding| G
```

How a call is confined (macOS; Linux has no sandbox yet):

```mermaid
flowchart TD
  P{purpose} -->|review, delegate| PC{agy outside trustedWorkspaces,<br/>or kiro-acp with --allow-exec?}
  PC -->|yes| E0[refuse]
  PC -->|no| RO[read-only argv per runner<br/>permission-mode default, trust-tools,<br/>codex read-only, agy plan + session allowlist]
  P -->|review --allow-exec| X
  P -->|investigate| X
  P -->|delegate --allow-edits| W[write-capable argv, no sandbox<br/>repo files may change]
  X[exec argv: Bash, execute_bash,<br/>codex danger-full-access] --> S{sandbox-exec available?}
  S -->|no, review| E1[refuse]
  S -->|no, investigate| E2[warn, run unrestricted]
  S -->|yes| G{inside a git repo,<br/>path without a double quote,<br/>root does not contain HOME?}
  G -->|no| E4[refuse]
  G -->|yes| B[snapshot git status] --> SB[run under profile:<br/>outermost repo read-only, ignored dirs writable,<br/>.env* .git and git dirs denied,<br/>pi agents and extensions dirs denied]
  SB --> C{status changed or unreadable?}
  C -->|yes| E3[error, result discarded]
  C -->|no| OK[return result]
  SA[Pi subagent: bash and no edit/write<br/>scout, reviewer-spec, reviewer-edge] --> SM{macOS?}
  SM -->|no| NB[run without bash, warn on stderr]
  SM -->|yes| SG{inside a git repo?}
  SG -->|no| E5[refuse to start]
  SG -->|yes| SP[pi child under the same profile<br/>no status snapshot]
```

## Kiro gateways: install, update, uninstall

| | `:7788` gateway (`scripts/kiro-gateway/kiro-gateway.sh`) | `:7789` ACP bridge (`scripts/kiro-acp/kiro-acp.sh`) |
|---|---|---|
| Runs as | Docker container `kiro-gateway` | background `uv run main.py` in `~/.pi/agent/kiro-acp` |
| Install | `init` | `install` (needs `uv`) |
| Update | `update`; recreates the container when the image or `~/.env.kiro-gateway` changed | `update` (pulls before stopping) |
| Stop / start | `stop` / `start` | `stop` / `start`, `status` |
| Uninstall | `uninstall` | `uninstall` |
| Left behind | proxy key in the credential store (Keychain, `secret-tool` or `credentials.json`), shell aliases, `~/kiro-gateway-logs`, `~/.hermes/.env` key | proxy key in the credential store |

`kiro-acp` is experimental and kept only for A/B comparison (`bridge:acp` vs `bridge:http-gateway` in Langfuse). The bridge drops the Claude Code or Codex tools, skills and MCP definitions that the client sends, so a `kiro-acp` run behaves like `kiro-cli` with extra hops. For review and investigate use `kiro-cli:*`; for work that needs the full Claude Code harness use `kiro-gw:*`. Remove the path if the A/B shows no benefit. `:7789` is not started at boot; start it when you want ACP A/B runs. Its tools are denied (`ACP_TRUST_TOOLS=false`), and every request opens a fresh session with the full transcript and no prompt cache, so use it for short read-only checks, not long interactive sessions.

## Local Langfuse Container & Switching to Remote

Start a lightweight local Langfuse v2 stack (`langfuse-web` + `postgres:16-alpine` on `127.0.0.1:3000`) with auto-seeded project & API keys written to `~/.pi/agent/langfuse.env`:

```bash
bash scripts/langfuse-up.sh              # start
bash scripts/langfuse-up.sh --update     # pull newer images and recreate
bash scripts/langfuse-up.sh --down       # stop; keeps data volumes and credentials
bash scripts/langfuse-up.sh --uninstall  # delete data volumes and generated env files (asks first)
```

To switch to your remote Langfuse server (e.g. `https://langfuse.example.com`) once it is ready, edit `~/.pi/agent/langfuse.env` with the remote `LANGFUSE_HOST` and keys, then run `/langfuse reload` and `/langfuse ping` inside Pi — no restart or code changes needed.

To also export outside CLI sessions (Claude Code, Codex CLI, `agy`, and native `kiro-cli` via `--agent kiro`) into Langfuse idempotently with `turns_per_trace`, `tool_calls_per_trace`, `tool_success_rate`, and `cache_hit_rate` scores, run `python3 scripts/sync-cli-sessions.py` (thin CLI over `scripts/cli_sync/` with a unified `AgentAdapter` per CLI; `--hook-bg claude|codex|agy` from Stop hooks, and automatically triggered in the background after `outside-agent.sh` `kiro-cli` runs). Background syncs sweep the past 7 days (`--since-hours 168`) under a per-host lock, back off exponentially on upload failures (`1h → 2h → … → 24h` cap), and recycle already-synced local sessions older than 30 days (`--prune-days 30`, overridable via `LANGFUSE_PRUNE_DAYS`). `kiro-gateway` skips `pi,claude-cli,codex` by default (`LANGFUSE_SKIP_CLIENTS`) so proxy traces never double-count synced CLI spend.

### Where traces come from

```mermaid
flowchart LR
  Pi[Pi: langfuse-trace.ts<br/>harness:pi] --> L
  H[Claude / Codex / agy Stop hook<br/>sync-cli-sessions.py<br/>harness:claude-cli, codex, agy] --> L
  K[native kiro-cli sessions<br/>outside-agent.sh auto-sync / --agent kiro<br/>harness:kiro-cli] --> L
  G[kiro-gateway :7788<br/>telemetry.py<br/>harness:client] --> L
  AN[agent-native export-langfuse.py<br/>harness:agent-native] --> L
  L{LANGFUSE_API_MODE}
  L -->|default| I[/api/public/ingestion/]
  L -->|otel or v4| O[/api/public/otel/v1/traces + ingestion for scores/]
  I --> S[(Langfuse)]
  O --> S
  I -. send failed .-> SP[(~/.pi/agent/langfuse-spool/host/)]
  O -. send failed .-> SP
  SP -. drained on next flush; files older than 14 days pruned .-> S
```

Filter by harness with the `harness:*` tag, and by bridge (`bridge:http-gateway`, `bridge:acp`, `bridge:kiro-cli`) to compare transports. `langfuse-switch.sh test` also checks the OTLP endpoint when `LANGFUSE_API_MODE` is `otel` or `v4`.

## Integrating with `agent-native`

For heavy, crash-resumable, or unattended multi-agent pipelines (`Plan → Implement → Verify → Review`), delegate one-way from Pi to [`agent-native`](../agent-native) while sharing `h2-workflow/catalog.json` and local Langfuse:

- Generate `agent-native`'s roster from `catalog.json`: `python3 ../agent-native/scripts/generate-agents-config.py --backend kiro --out /tmp/agents-kiro.json`
- Export `agent-native` run bundles into Langfuse: `python3 ../agent-native/scripts/eval/export-langfuse.py <bundle-dir> --push`
- Full walkthrough: [`agent-native/docs/use-cases.md`](../agent-native/docs/use-cases.md#7-integrating-with-h2-workflow--langfuse)

## Notes

- **Zero hardcoded secrets:** `scripts/sync-host.py` (called by `setup-host.sh` and `host-sync.ts`) writes `~/.pi/agent/models.json` using `!agent-cred get kiro-gateway proxy-key` (the credential store), or `$KIRO_PROXY_KEY`, and never touches `~/.pi/agent/langfuse.env` or `~/.pi/agent/auth.json`.
- **Idempotent host sync:** CLI hook sync only upserts managed entries for CLIs already present on the host, preserving all other hooks; shell rc sync writes one `# >>> h2-workflow env >>>` fence sourcing `~/.pi/agent/workflow-env.sh` with `${VAR:-default}` so explicit user overrides win.
- **Subagents skip `polish-input`:** Child `pi` processes spawned by `subagent` automatically set `POLISH_DISABLE=1`.
