# Subagents

## Subagent models and usage limits

Bundled roles declare a `tier` (`strong` or `fast`) and, for the two reviewers, `crossFamily: true`, not fixed models. `crossFamily: true` steers reviewers away from both other parallel `crossFamily` tasks and the master session model's family whenever another family is usable (in single, parallel, chain, and retry modes, as well as `/agents`). `catalog.json` `subagentTiers` lists the model ids of each tier in preference order and `subagentProviderOrder` the providers; a `model:` list in a user or project override still wins. Models matching `subagentLowPriority` (Antigravity's Claude, a small quota) are tried only after every other candidate.

When Pi runs on the `antigravity` provider (`pi-agy-provider`), `subagent` is currently exposed as a lazy MCP tool (`pi__subagent`) subject to Antigravity's ~3-minute MCP tool timeout; the extension injects an `h2-subagent` system-prompt section on `before_agent_start` only for `antigravity` sessions so the model can discover the tool and scope tasks accordingly.

Edit `subagentTiers` for model preference; outside-agent names are derived through `outsideAgentModelNames`, with `outsideAgents` pins taking precedence (currently Kiro GPT).

Tier-derived candidates are quota-ordered: below 60% first (lower usage buckets first), then demoted at 60% and last-resort at 85%, with recovery hysteresis. Low-priority models remain last, and explicit `models:` lists are never reordered.
Quota snapshots refresh asynchronously at startup/reload and after 20 minutes when the agent settles; dispatch reads the cached snapshot overlaid with recent server headers. The tighter of the 5h and weekly windows wins. Claude server headers are captured from Pi responses; Codex headers are available only with Pi `transport` set to `sse`, while the default WebSocket uses Codex CLI readings.

- `~/.pi/agent/state/host-models.json` caches what a fresh `pi --list-models` reports, i.e. what a child pi can actually use. It is re-probed only when missing, when the session's model inventory changes, or when a model turns out not to exist. A key or auth failure marks that model unusable for a day.
- `~/.pi/agent/state/limits.json` holds usage and rate limits for subagents and outside agents alike, written by `scripts/limits.py` (one parser and store, under a lock). When a model or CLI reports a limit, the reset time `n` is parsed from the message (absolute or relative, time zones, epoch), or the quota group's default is used, and it is blocked until `n` plus a random 0–10 minutes. An exhausted quota blocks its whole group (`catalog.json` `quotaGroups`, e.g. Pi's `anthropic` on OAuth and `direct:claude` share `claude-sub`; Antigravity bills Gemini (`antigravity-gemini`, shared with `agy:gemini`) and Claude (`antigravity-claude`) separately); a short burst blocks only that model or agent. Once `until` passes it is eligible again.
- A subagent that hits a limit or an unusable model before making any tool call is retried on the next candidate; one that already made tool calls is not re-run, and its header says `rate-limited until HH:MM; partial work, not re-run`. `529 overloaded` moves to another model without recording a limit.
- `/agents` shows each role's allocation, the cache, and the active limits; `python3 scripts/limits.py status` and `outside-agent.sh status` list them too.
- `outside-agent.sh reset <agent>` clears that agent and its whole quota group, which also frees Pi models on the same plan (e.g. `reset direct:claude` clears `claude-sub`, including Pi's `anthropic` on OAuth); a bare `reset` clears only outside-agent limits.

## Sandbox for read-only subagents

Agent files in `agents/*.md` list `tools:` that Pi enforces. `bash` can write, so an agent that has `bash` and no `edit`/`write` (`scout`, `reviewer-spec`, `reviewer-edge`) is read-only and runs in a sandbox. The `subagent` extension derives that from `tools:`, so a typo in `sandbox:`, a missing field, or a user or project override of the same name cannot switch it off; `sandbox: readonly-repo` only forces it for an agent without `bash`. The agent's `pi` process runs under the same `sandbox-exec` profile as `outside-agent.sh run --allow-exec` (`outside-agent.sh sandbox-profile --cwd <dir>` prints it).

- The profile protects the outermost git repo around `cwd`, so a `cwd` in a nested repo or submodule does not leave the parent writable. It also denies `~/.pi/agent/{agents,extensions,bin,host-local.json,host-local.json.lock,outside-agents.conf}` (or `$PI_CODING_AGENT_DIR`), symlink hops, and ancestor directories so a sandboxed agent cannot alter agent definitions or local scopes for the next run.
- Untrusted project-local agents (`.pi/agents/*.md` outside a trusted session project directory) fail closed without an interactive UI and cannot be bypassed via LLM-supplied `confirmProjectAgents: false`.
- Parallel `crossFamily` dispatches emit an aggregate post-retry `WARNING:` header if members collide on the same model family, use unverified `"other"` families, fall back to the session default, or fail; single/chain `crossFamily` dispatches disclose `same family as session`, and chain outputs include per-step model labels on both success and failure.
- On macOS an agent in a sandbox refuses to start outside a git repository.
- Elsewhere there is no sandbox, so the agent runs without `bash` and a warning goes to the run's stderr (visible in the expanded view, not in the model's result).
- The prompt file for `--append-system-prompt` is written outside the repo even if `TMPDIR` points inside it.
- Probed with a real subagent on macOS: `echo x > file` in the repo was denied, a write outside the repo and `git log` succeeded, and the same agent without a sandbox wrote the file. Tests that call `sandbox-exec` cannot run inside the sandbox (it cannot nest), and a test that writes to a directory not ignored by git is denied.
- `planner` has no `bash` and `tdd-worker` edits by design.
