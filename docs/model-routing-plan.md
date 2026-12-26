# Model routing and host capability plan

Status: Phases 1–6 implemented (2026-12-26).

## Requirements

1. `claude`, `codex`, `agy` and `pi` each run on their own, as a main session or as a delegate.
2. Each host declares what it supports in its own `~/.pi/agent/host-local.json`; hosts differ.
3. kiro-gateway runs on exactly one host; other hosts never assume or probe it.
4. Every provider stays in use. Whichever weekly quota is tight is used less, and the ranking is recomputed at least on Pi startup and `/reload`, not hand-edited.
5. Changing a model preference is one edit in one place.

## Findings

- **No proactive quota handling.** Subagents and outside agents rank candidates in a fixed order and block a model or quota group only after it returns a rate-limit error (`scripts/limits.py`, `extensions/lib/subagent-allocation.ts`, `scripts/outside_agents/state.py` `order_candidates`).
- **Outside-agent order is least-recently-used first** (`state.py` `order_candidates`); the order in `outside-agents.conf` is only a tie-break. The caller's family goes last only for `review`/`investigate`, not `delegate`.
- **Model choice is spread over many places that drift:**
  - `catalog.json`: `subagentTiers`, `outsideAgents` better/normal tables, `subagentTierPatterns` (`terra` listed as strong, `gpt-6.1-terra` listed as fast), `pricing` (every `gpt-5|gpt-6` at 2/10), and `providers.kiro-claude.models[].cost`.
  - The kiro-gateway pricing patch and the fallbacks in `kiro-gateway.sh`.
  - `polish-input.ts` and `polish_engine.py`.
  - Tests that pin real model ids.
- **Family detection is implemented four times** (`model-family.ts`, `outside_agents/catalog.py`, and the `cli_sync` parsers `agy.py` and `kiro.py`), with two vocabularies (`gpt` vs `openai`).
- **Host capability is scattered** across `outside-agents.conf` (written once, never refreshed; it still said codex was not on PATH after codex was installed), `host-models.json`, PATH probes and credential checks. `host-local.json` only holds `profiles`.
- **Usage data is incomplete:**
  - Pi subagent children run with `--no-session`, so their usage is not recorded.
  - Polish and compaction calls record no usage.
  - `cli_sync` does not parse Codex `rate_limits`.
- **Running `update-all.sh` from the dev checkout moves global state onto that checkout.** It points the Claude, Codex and agy hooks, `agent-cred`, `lib.sh` and the sync state at the dev checkout instead of the installed clone. `sync-host` uses the directory of the script it runs from. Found on 2026-12-26 and restored by hand.
- **Pi's default model drifts.** `defaultProvider`/`defaultModel` in `~/.pi/agent/settings.json` are marked "Automatic" and appear to change when `/model` is used. On this host the default was `anthropic/claude-opus-5-5`.

### Quota sources

| Quota | Source | Covers other hosts and the phone |
|---|---|---|
| Antigravity (Gemini, Claude/GPT) | `agy usage`, reported by the server | yes |
| ChatGPT/Codex | Codex CLI `rate_limits` in `~/.codex/sessions` JSONL; Pi server headers when `transport` is `sse` (default WebSocket emits none) | yes, as of the latest reading |
| Claude subscription | Pi Anthropic server headers; local weekly burn estimate when unavailable | server readings: yes; estimate: no, lower bound |
| Kiro | credits in local sessions | single host |

For server readings, the tighter of the 5h and weekly windows wins. Snapshots refresh on startup/reload and in the background after 20 minutes when the agent settles.

### Seven-day burn on this host (2026-12-26)

| Quota | Used |
|---|---|
| Claude subscription | over 80% |
| Antigravity Gemini | 36% |
| Antigravity Claude/GPT | 3% |
| Codex | about 1% |

Claude subscription spend by source (estimated):

| Source | Share |
|---|---|
| Claude Code internal subagents | ~34% |
| Pi main session | ~33% |
| Claude Code interactive | ~29% |
| `direct:claude` | ~4% |

## Decisions

| Question | Decision | Rejected |
|---|---|---|
| Distribution | Keep the git package on every host: commit, push, then `update-all.sh` on each host. | Switching the dev host to a local-path install. |
| Model preference | `subagentTiers` is the only ladder. Outside-agent better/normal are derived from it by family, with a small name map (`opus`, `-medium`) and optional pins. | Keeping parallel per-runner tables; a catalog v2 rewrite. |
| Pricing | `catalog.json` stays authoritative, with parity tests. Pi's `models-store.json` may be used to check or propose prices, never read at run time. | Reading `models-store.json` first at run time. |
| Quota | One rule for every quota group, recomputed on Pi startup and `/reload`. Server-reported numbers win over estimates. A group near its cap moves down the order but is never removed. | Static preference edits; special-casing Claude. |
| Fluctuation (several hosts, phone) | Compare in 10% buckets. A demoted group needs to fall 5 points below the cap to recover. Show the source (server or estimate) and the time of each number. A Claude estimate counts as a lower bound, optionally calibrated from a manual `/usage` reading. | Re-ranking on every dispatch. |
| Main session model | Do not pin it and do not switch it automatically for now. Show it and warn when its quota group is near its cap. | Pinning `gpt-6.1-sol`; automatic `pi.setModel`. |
| Claude Code subagents | Leave unchanged. | Forcing Haiku. |
| Pi as a delegate | Add a `pi` outside-agent runner, read-only at first (details below). | Inferring h2 roles inside a plain `pi -p` call. |
| Dispatchers | Keep subagents and outside agents separate. | Merging them into one roles × runners dispatcher. |
| kiro-gateway | `host-local.json` declares `kiroGateway.mode` as `none` or `local`; nothing probes `:7788` unless the mode is `local`. | Cross-host fleet validation (there is no fleet manifest). |

### How the `pi` runner picks its model

- `--model` given: use it.
- Otherwise: use Pi's current `defaultProvider`/`defaultModel`.

Every run prints and logs the model and where it came from, for example:

```
used=pi model=anthropic/claude-opus-5-5 source=settings.json defaultModel (mtime …)
```

The same line goes to `outside-agent-runs.jsonl` and Langfuse, and the run warns when that model's quota group is near its cap.

## Phases

Each phase ships on its own. Tests are written first.

### 1. Consistency guards

Tests:
- Every tier id has a non-zero price.
- Kiro provider costs and the pricing-patch rules match `catalog.json`.
- No tier id is matched by another tier's name patterns (fails today on `terra`).
- TS and Python agree on a shared table of family test cases.
- A drift test fails when a selectable model id appears in production code outside `catalog.json`.

Changes:
- Fix `subagentTierPatterns`.
- Stop pinning real ids in `test_outside_agent.py` and `test_sync_host.py`.

### 2. Usage data

- Parse Codex `rate_limits` in `cli_sync`.
- Record Pi subagent child usage (role, model, tokens) from the parent.
- Record polish and compaction usage.

### 3. Quota snapshot and ranking — done

- Add a snapshot command: `agy usage`, Codex `rate_limits`, local Claude/Kiro burn with an optional calibration. Cached; computed on `session_start` (`startup`/`reload`).
- Use it to rank candidates within a tier in subagent allocation and in outside-agent ordering.
- Apply the caller-family-last rule to `delegate` too.

Tests:
- Exact versus estimated sources.
- Bucketing and the recovery margin.
- A group at or above its cap is demoted, never dropped.
- Reviewers keep distinct families.

### 4. One ladder — done

- Derive the outside-agent models from `subagentTiers`.
- Move the polish models and the kiro-gateway fallbacks onto the catalog.

Tests:
- A fixture tier edit changes both subagent and outside-agent picks.
- Pins win over derived models.
- Legacy `outsideAgents` catalogs still load.

### 5. `host-local.json` v2

Phase 5a — done: v2 reader and outside-agent selection, detection and migration.

Phase 5b — done: gateway mode gating, installed-package sync guard, and host configuration diagnostics.

- Declares allowed harnesses, providers, outside agents and `kiroGateway.mode`, plus a `detected` cache that never enables anything on its own.
- Migrate `outside-agents.conf`, which stays readable for one release.
- Gate `kiro-provider.ts` and `update-all.sh` on `kiroGateway.mode`.
- Make `sync-host`/`update-all` refuse, or warn and use the installed clone, when run from a checkout that is not the installed package (see Findings).

### 6. `pi` outside-agent runner — done

- Read-only at first.
- Model chosen as described above.
- Reuses the existing sandbox.

## Open questions

- Quota thresholds: demote at 60%, last resort at 85%.
- Whether a non-interactive Claude usage source exists.
- Whether the main session should later switch model automatically, after a week of warnings.
