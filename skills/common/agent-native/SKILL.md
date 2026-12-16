---
name: agent-native
description: Hand off heavy, repeatable, or unattended multi-agent coding pipelines (Plan -> Implement -> Verify -> Review) from Pi to the Rust agent-native orchestrator, and export recorded runs to Langfuse. Use when the user asks to run a durable DAG pipeline, record an evaluation bundle, compare models with record-run.sh, or offload a large multi-stage task out of the main Pi context.
---

# agent-native (Durable Multi-Agent Pipeline Handoff)

Delegate **one-way** (`Pi -> agent-native -> worker CLIs`). Never have `agent-native` invoke Pi recursively.

## When to Use `agent-native` vs. Staying in Pi

- **Stay in Pi (`pi-workflow`)** for: exploring a repo, clarifying requirements/DoD, debugging, quick fixes, or ad-hoc `/intake`, `/plan`, `/tdd`, `/review`.
- **Hand off to `agent-native`** for:
  - Repeatable multi-stage DAGs (`Plan -> Implement -> Verify -> Cross-Model Review`) with strict `verify_cmd` contracts.
  - Long, unattended, or crash-resumable runs (Postgres checkpoints, retries, budgets, approval gates).
  - Controlled A/B model evaluations (`record-run.sh` + `export-langfuse.py`).

## Standard Handoff Flow

Assuming `AGENT_NATIVE_DIR="${AGENT_NATIVE_DIR:-$HOME/Project/agent-native}"`:

### 1. Generate `agents.json` from `pi-workflow/catalog.json`

```bash
python3 "$AGENT_NATIVE_DIR/scripts/generate-agents-config.py" \
  --backend kiro \
  --out /tmp/agents-kiro.json
# Backends: kiro (kiro-gw:claude + kiro-gw:gpt), agy (agy:gemini), or direct (direct:claude + direct:gpt)
```

### 2. Start `agent-native-server` (with `kiro-gateway` env vars for `--backend kiro`)

Build once if binaries are missing or stale:
```bash
(cd "$AGENT_NATIVE_DIR" && ./scripts/cargo-run.sh build -p agent-native-server -p agent-native-cli)
```

Boot the server pointing at `$TARGET_REPO`:
```bash
PROXY_KEY="$(security find-generic-password -s "agent-skills-setup:kiro-gateway" -a "proxy-key" -w)"
export ANTHROPIC_BASE_URL="http://localhost:7788"
export ANTHROPIC_API_KEY="$PROXY_KEY"
export OPENAI_BASE_URL="http://localhost:7788/v1"
export OPENAI_API_KEY="$PROXY_KEY"
export TARGET_REPO=/path/to/target-repo

export AGENT_NATIVE_SERVER="http://127.0.0.1:8080"
export AGENT_NATIVE_TOKEN="change-me-dev-token"

(cd "$AGENT_NATIVE_DIR" && ./target/debug/agent-native-server \
  --bind 127.0.0.1:8080 \
  --api-token "$AGENT_NATIVE_TOKEN" \
  --no-fail-fast \
  --agents-config /tmp/agents-kiro.json)
```

### 3. Prepare `task.json` (always include `verify_cmd`) and Run

Ensure the task context JSON specifies `task`, `dod`, and `verify_cmd` (e.g. `"verify_cmd": "python3 -m unittest discover -s tests -v"`). Then run a recorded pipeline into a bundle directory **outside** `$TARGET_REPO`:

```bash
(cd "$AGENT_NATIVE_DIR" && ./scripts/eval/record-run.sh \
  --bundle-dir /tmp/eval-bundles/run-01 \
  --target-repo "$TARGET_REPO" \
  --workflow ./examples/repo-crud/crud-workflow.json \
  --context /path/to/task.json \
  --roster /tmp/agents-kiro.json \
  --label "my-run" \
  --host-label "local-mac")
```

### 4. Export Recorded Run to Langfuse

```bash
# Dry-run summary & scores
python3 "$AGENT_NATIVE_DIR/scripts/eval/export-langfuse.py" /tmp/eval-bundles/run-01

# Push idempotently to local Langfuse (~/.pi/agent/langfuse.env)
# Use --capture metadata to omit prompt/output text; default is sanitized (redacted).
python3 "$AGENT_NATIVE_DIR/scripts/eval/export-langfuse.py" /tmp/eval-bundles/run-01 --push
```

### 5. Inspect Result & Report Back
- Review `git -C "$TARGET_REPO" status -s` and `git -C "$TARGET_REPO" diff`.
- Check node statuses and scores (`workflow_success`, `node_success_rate`, `verify_passed`, `cache_hit_rate`) in `record.json` or Langfuse (`http://localhost:3000`).
- Never store evaluation bundles inside `$TARGET_REPO` (they contain verbatim prompts/diffs).
