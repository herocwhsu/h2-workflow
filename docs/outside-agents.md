# Outside agents

Canonical IDs are `<runner>:<family>`. Legacy names still work everywhere (`--agent`, `outside-agents.conf`).

Edit `catalog.json` `subagentTiers` to change model preference. Outside-agent names are derived by family and translated by `outsideAgentModelNames`; `outsideAgents` pins override them (currently Kiro GPT).

| Runner | Transport | IDs (legacy alias) | Default pool |
|---|---|---|---|
| `kiro-cli` | native `kiro-cli chat --no-interactive`, no daemon | `kiro-cli:claude` (`kiro-claude`), `kiro-cli:gpt` (`kiro-codex`) | yes, tried first |
| `kiro-gw` | `claude`/`codex` CLI through Docker gateway `:7788` | `kiro-gw:claude` (`claude-kiro`), `kiro-gw:gpt` (`codex-kiro`) | yes |
| `kiro-acp` | `claude`/`codex` CLI through ACP bridge `:7789` | `kiro-acp:claude` (`claude-kiro-acp`), `kiro-acp:gpt` (`codex-kiro-acp`) | no, opt-in only |
| `agy` | Antigravity CLI | `agy:gemini` (`agy`) | yes |
| `direct` | official CLI login | `direct:claude` (`claude`), `direct:gpt` (`codex`) | yes, if the CLI is installed |

## direct:pi

`direct:pi` (alias `pi`) uses Pi's current `defaultProvider` and `defaultModel` from its agent directory's `settings.json`, reporting the source and modification time on each run. Pin a model with `--agent direct:pi --model provider/id`; the source is then `--model`. This runner is read-only and refuses `--allow-edits`. Review with `--allow-exec` adds bash inside the existing OS sandbox; other purposes use read-only tools. A cached demoted quota group produces a warning, never an automatic model switch. The child loads no extensions, skills, or prompt templates, so it has no live Langfuse trace; the run is recorded in `outside-agent-runs.jsonl`.

## What each purpose may do

| Purpose | Tools | Writes |
|---|---|---|
| `review` | read files, search; `git` read commands except on `kiro-cli:*`, `kiro-acp:*`, `direct:claude`, `direct:pi` (see [Capabilities](#capabilities-and---needs)) | none |
| `review --allow-exec` | adds running commands (tests, scripts, `python`) | none to the repo; scratch directories and git-ignored build dirs are writable; macOS only |
| `investigate` | read, search, run any command | none to the repo (same sandbox); scratch and ignored build dirs are writable |
| `delegate` | same as `review` | none |
| `delegate --allow-edits` | all tools, edits allowed | repo files |

Enforcement differs by runner (probed on macOS, 2026-12-16):
- `review` and `delegate` without edits: `kiro-cli:*` refuses tools outside `--trust-tools`. `kiro-gw:claude` runs with `--permission-mode default` and `direct:claude` with `--permission-mode plan` (no shell allowlist), so a user `defaultMode: bypassPermissions` in `~/.claude/settings.json` cannot widen the allowlist. `kiro-gw:gpt`, `direct:gpt` and `kiro-acp:gpt` run in codex's `read-only` sandbox. `agy` runs `--mode plan --settings <AGY_REVIEW_ALLOW only>`, which replaces your global `~/.gemini/antigravity-cli/settings.json` allowlist. `agy` enforces that only inside its `trustedWorkspaces`; in any other directory it wrote a file during testing, so the call is refused there.
- `review --allow-exec` and `investigate`: the call runs under `sandbox-exec`. The repo's real path is write-protected, except git-ignored directories (the running/linked `h2-workflow` checkout itself is fully write-protected, including git-ignored directories such as `__pycache__`, to prevent code poisoning). `.env*`, `.git` and git's own directories are denied even inside those (in a linked worktree they live outside the root). This stops shell redirects, `python open(..., 'w')` and file-write tools on every runner. The repo's `git status` is read before and after, including after a timeout, and the result is discarded with an error if it changed or cannot be read. With the sandbox active, a directory that is not a git repository, a repo path containing a double quote, or a root that contains your home directory is refused. `--allow-exec` is also refused without `sandbox-exec` (Linux is not implemented yet) and for `kiro-acp`; `investigate` without it prints a warning and runs unrestricted. codex runs with `danger-full-access` under this sandbox, because its own `workspace-write` sandbox cannot nest inside `sandbox-exec`.
- Not restricted: reads (a reviewer can read `~/.ssh`), the network, and writes outside the repo (`~/.zshrc`, LaunchAgents; `~/.gitconfig`, `~/.config/git`, `.husky/`, `.pi/`, `~/.pi/agent/{agents,extensions,bin,host-local.json,host-local.json.lock,outside-agents.conf,trust.json,settings.json}`, the linked/running `h2-workflow` checkout, `OUTSIDE_AGENT_DIR/outside-agents.conf`, `~/.agent-skills-setup/outside-agents.conf`, their symlink hops, and ancestor directories are write-protected so a sandboxed agent cannot alter future runs). Hard links to tracked files and a project `.pi/agents` planted in a directory above the repo are not covered. Work handed to a daemon (`launchctl submit`, `docker run -v`) is done by an unsandboxed process and can still change the repo.
- `direct:claude` and `direct:gpt` could not be probed (not logged in on the test host); `direct:gpt` uses the same argv shape as `kiro-gw:gpt`; `direct:claude` runs `--permission-mode plan` in review and has no git allowlist.

### Capabilities and `--needs`

A plain `review` gives each agent a different toolset, so a caller that needs `git show` or `git diff` must pick the agent. `status --json` lists `capabilities` per enabled agent (`read`, `grep`, `git_read`); with `--cwd`, `agents`, `runners`, `families`, `skipped` and `capabilities` list only agents the repo's scope allows (all empty when no scope matches). The table lives in `catalog.py` and `test_outside_capabilities.py` fails if it drifts from `build_argv`.

| Plain `review` | `git_read` |
|---|---|
| `kiro-gw:claude`, `kiro-gw:gpt`, `agy:gemini`, `direct:gpt` | yes |
| `kiro-cli:*`, `kiro-acp:*`, `direct:claude`, `direct:pi` | no (files and search only; `kiro-acp:gpt` is marked no because git under its read-only sandbox was not probed) |

`--needs git_read` (review only) keeps only authorized agents that have the capability. It runs after the scope and harness checks, so it can only narrow the set. It never turns on `--allow-exec`. If no authorized agent qualifies, or a pinned `--agent` lacks it, the call exits 2 without launching anything. Without `--needs`, `kiro-cli:*` still sorts first, and its prompt starts with a note that shell and git are unavailable and that it must say so if the change set is not in the prompt. With `--allow-exec` every agent except `kiro-acp:*` can run git. Embedding the diff in the prompt works for any agent.

A prompt over 120,000 bytes (UTF-8, from the argument or `--prompt-file`) is refused with exit 2 before any agent starts. Every runner passes the prompt as one command-line argument, and Linux caps one argument at 131,072 bytes (macOS allows about 1 MB), so `--prompt-file` does not lift the cap. Name file paths in the prompt and let the agent read them. The `kiro-gw:*` runners also pass the prompt through `shlex.join`, which turns every `'` into five bytes; a prompt full of quotes can pass the 120,000-byte check and still be refused for that runner when its final command line has an argument of 131,072 bytes or more. That refusal is per runner, so the call moves on to the next candidate (a pinned `--agent` or the last candidate ends with exit 2). A prompt containing a NUL byte is refused up front. The Pi `outside_agent` tool passes the prompt as an argument to the script, so a prompt above the OS limit (about 1 MB on macOS) fails in Pi's own spawn with `E2BIG` before this check runs.

A denied tool call is detected only when the run fails (exit not 0) or prints nothing; the exception is `agy`, whose exit-0 run is also discarded when its stderr names a refused tool. A successful review that quotes a denial is never discarded.

Ordering for one call: agents whose quota is limited in `limits.json` are dropped (see [Subagent models and usage limits](subagents.md#subagent-models-and-usage-limits); `outside-agent.sh reset <agent|quota-group>` clears one). The rest are sorted by, in priority order: caller's own model family last (including `delegate`), recent auth failure last, quota band and bucket, transport tier (`kiro-cli`/`kiro-acp` before `kiro-gw`), then least recently used. Candidates are tried in that order until one succeeds.

Quota usage at 60% demotes a group; at 85% it becomes a last resort within the higher-priority ordering. Below 60%, lower usage buckets come first.
The snapshot is refreshed at Pi startup/reload; outside-agent ordering only reads the cache and never refreshes it.

```bash
~/.pi/agent/bin/outside-agent status --cwd /path/to/repo [--json]                # check local per-repo scope
outside-agent.sh run --purpose review --from gemini --cwd /path/to/repo "..."    # automatic (within scope)
outside-agent.sh run --purpose review --from gemini --runner kiro-cli --family gpt "..."
outside-agent.sh run --purpose review --needs git_read --from gemini "..."       # only agents that can run git show/diff
outside-agent.sh run --purpose review --allow-exec --from gemini "..."           # reviewer may run tests, repo write-protected
outside-agent.sh run --purpose review --from gemini --runner kiro-acp "..."      # opt-in, read-only
outside-agent.sh run --purpose delegate --from gemini --agent kiro-cli:claude --allow-edits "..."
outside-agent.sh run --purpose delegate --from gemini --tier better --allow-edits "..." # override normal -> better tier
outside-agent.sh status [--cwd <dir>] [--json] | init [--force] | reset [agent|group]
```

Each successful `run` prints `[outside-agent] used=<agent> [tier=…] [model=…] family=<fam> same_family=true|false|unknown [source=…] skipped=<…>` on stderr (`--from` also accepts `unknown`). Pi's `outside_agent` tool fails loud on empty stdout or missing `used=` metadata and surfaces `skipped` and same-family / unverified-family warnings in its result header.

## Pi on Antigravity (`pi-agy-provider`)

When Pi's active model uses the `antigravity` provider, `pi-agy-provider` strips Pi's `<tools>` block and currently exposes non-core extension tools (`outside_agent`, `subagent`) as lazy MCP tools (`pi__outside_agent`, `pi__subagent`) with a ~3-minute MCP tool-call timeout (which also applies to `pi__bash`). The extension injects an `h2-outside-agent` system-prompt section on `before_agent_start` (only for `provider === "antigravity"`) that points to the lazy schema under `~/.gemini/antigravity-cli/mcp/<server>/` and provides a detached `outside-agent.sh run --prompt-file ...` command for reviews or investigations that may exceed 3 minutes.

## Host-local configuration

`~/.pi/agent/host-local.json` v2 holds `harnesses` (per-harness allow flags), `outsideAgents` (canonical enabled IDs), `outsideAgentScopes` (per-repo authorization scopes), `kiroGateway.mode` (`none` or `local`), `quota`, and `detected` (init's informational path/version cache). Missing harness flags allow that harness. Gateway candidates require local mode; if mode is absent, an existing `kiro-gateway.state` implies local. Detection never enables a harness.

### Per-repo scopes (`outsideAgentScopes`)

An enabled agent in `outsideAgents` means the CLI is installed, not permission to share a repository. `outside-agent.sh run` (and its stable `~/.pi/agent/bin/outside-agent` symlink managed by `sync-host.py`) enforces `outsideAgentScopes` **fail-closed**: if `host-local.json` is absent, corrupt, missing `outsideAgentScopes`, or has no matching entry for `--cwd` (or the current directory when omitted), `run` exits 2 before launching any CLI.

```json
"outsideAgentScopes": [
  {
    "repo": "/abs/path/to/repo",
    "agents": ["direct:claude", "agy:gemini"],
    "allow": ["review"]
  }
]
```

- **Repo matching:** compares canonical `git-common-dir` (ignoring ambient `GIT_*`), so subdirectories, symlinks, and linked worktrees match automatically while sibling repos, nested repos, separate clones, and non-git directories do not.
- **Agents:** canonical IDs only (no aliases); `direct:pi` is disallowed because its provider follows mutable `settings.json`. Both pinned calls (`--agent`, `--runner kiro-acp`) and fallback ordering are intersected with the matched `agents` list.
- **Capabilities (`allow`, default `["review"]`):** explicit flat tokens — `review` (read-only), `review-exec` (`review --allow-exec`), `investigate`, `delegate` (read-only), `delegate-edits` (`delegate --allow-edits`).
- **Boundaries:** scopes authorize the execution context only (not prompt-content DLP) and never replace sandbox, network, or platform approvals. `status --cwd <dir> [--json]` inspects the scope for `<dir>` without exposing other repos' paths; `sync-host.py --doctor` fails on invalid schemas and warns on absent scopes or missing repo paths.

When `outsideAgents` is absent, the legacy `outside-agents.conf` remains in use. Run `outside-agent.sh init --migrate` to copy its enabled entries without probing or deleting the file. `init` probes and writes the new list only when absent; `init --force` replaces it. Check `status` for the source and skipped agents.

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
