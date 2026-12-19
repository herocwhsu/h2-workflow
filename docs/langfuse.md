# Langfuse

## Local Langfuse container and switching to remote

Start a lightweight local Langfuse v2 stack (`langfuse-web` + `postgres:16-alpine` on `127.0.0.1:3000`) with auto-seeded project & API keys written to `~/.pi/agent/langfuse.env`:

```bash
bash scripts/langfuse-up.sh              # start
bash scripts/langfuse-up.sh --update     # pull newer images and recreate
bash scripts/langfuse-up.sh --down       # stop; keeps data volumes and credentials
bash scripts/langfuse-up.sh --uninstall  # delete data volumes and generated env files (asks first)
```

To switch to your remote Langfuse server (e.g. `https://langfuse.example.com`) once it is ready, edit `~/.pi/agent/langfuse.env` with the remote `LANGFUSE_HOST` and keys, then run `/langfuse reload` and `/langfuse ping` inside Pi — no restart or code changes needed.

To also export outside CLI sessions (Claude Code, Codex CLI, `agy`, and native `kiro-cli` via `--agent kiro`) into Langfuse idempotently with `turns_per_trace`, `tool_calls_per_trace`, `tool_success_rate`, and `cache_hit_rate` scores, run `python3 scripts/sync-cli-sessions.py` (thin CLI over `scripts/cli_sync/` with a unified `AgentAdapter` per CLI; `--hook-bg claude|codex|agy` from Stop hooks, and automatically triggered in the background after `outside-agent.sh` `kiro-cli` runs). Background syncs sweep the past 7 days (`--since-hours 168`) under a per-host lock, back off exponentially on upload failures (`1h → 2h → … → 24h` cap), and recycle already-synced local sessions older than 30 days (`--prune-days 30`, overridable via `LANGFUSE_PRUNE_DAYS`). `kiro-gateway` skips `pi,claude-cli,codex` by default (`LANGFUSE_SKIP_CLIENTS`) so proxy traces never double-count synced CLI spend.

## Where traces come from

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

For heavy, crash-resumable, or unattended multi-agent pipelines (`Plan → Implement → Verify → Review`), delegate one-way from Pi to [`agent-native`](../../agent-native) while sharing `h2-workflow/catalog.json` and local Langfuse:

- Generate `agent-native`'s roster from `catalog.json`: `python3 ../agent-native/scripts/generate-agents-config.py --backend kiro --out /tmp/agents-kiro.json`
- Export `agent-native` run bundles into Langfuse: `python3 ../agent-native/scripts/eval/export-langfuse.py <bundle-dir> --push`
- Full walkthrough: [`agent-native/docs/use-cases.md`](../../agent-native/docs/use-cases.md#7-integrating-with-h2-workflow--langfuse)
