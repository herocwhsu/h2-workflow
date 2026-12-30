# Host setup, credentials and uninstall

## New host setup

Node 24 or newer and Python 3 are required. Use the git package on every host so updates stay uniform:

```bash
# 1. Install Pi (if not installed)
curl -fsSL https://pi.dev/install.sh | sh

# 2. Install h2-workflow as a Pi git package
pi install git:github.com/herocwhsu/h2-workflow

# 3. Reconcile host files, CLI hooks, runtime venv, declared packages, and skill profiles
W="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/git/github.com/herocwhsu/h2-workflow"
python3 "$W/scripts/sync-host.py" --apply          # add --profile work,private,infra and/or --with-rules as needed

# 4. Probe usable outside agents (writes host-local.json) and check host tools
bash "$W/scripts/outside-agent.sh" init
bash "$W/scripts/outside-agent.sh" status
python3 "$W/scripts/sync-host.py" --doctor
```

Before running outside agents (`~/.pi/agent/bin/outside-agent run ...`), add per-repository `outsideAgentScopes` entries to `~/.pi/agent/host-local.json` (otherwise `run` fails closed with exit 2); see [Per-repo scopes (`outsideAgentScopes`)](outside-agents.md#per-repo-scopes-outsideagentscopes).

Open a new shell (or source your shell rc), start `pi` (or run `/reload`), and verify `/model` and `/agents`.

If you bootstrap directly from a local git clone instead of the git package, run `bash scripts/setup-host.sh` (optional `--profile ...`, `--with-rules`, `--skip-models`), then `bash scripts/outside-agent.sh init`. `setup-host.sh` exits 3 and prints `PARTIAL` when `pi` is not installed, after the host files were already written.

## Updating and migrating an existing host

Always run `update-all.sh` and `sync-host.py --apply` from the **installed** h2-workflow package, not a separate development checkout. Implicit `sync-host.py --apply` refuses a different checkout (exit 2); pass `--repo-dir` explicitly to override.

```bash
W="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/git/github.com/herocwhsu/h2-workflow"

# 1. Pull latest h2-workflow, reconcile host files/hooks, update Pi packages and enabled gateways
bash "$W/scripts/update-all.sh"

# 2. One-time migration from legacy outside-agents.conf -> host-local.json (idempotent; skips probing)
bash "$W/scripts/outside-agent.sh" init --migrate

# 3. Verify outside-agent config, per-repo scopes, and optional tools
~/.pi/agent/bin/outside-agent status --cwd /path/to/repo
python3 "$W/scripts/sync-host.py" --doctor
```

If this host has not yet configured `outsideAgentScopes` in `~/.pi/agent/host-local.json`, add an entry for each authorized repository before running external agents; see [Per-repo scopes (`outsideAgentScopes`)](outside-agents.md#per-repo-scopes-outsideagentscopes).

Then run `/reload` inside any open Pi session (or restart `pi`).

## Host-local v2 and optional per-host settings

`~/.pi/agent/host-local.json` preserves `profiles` and unknown keys:
- `harnesses` — optional per-harness allow flags (`claude`, `codex`, `agy`, `kiro-cli`, `pi`); missing flags default to allowed.
- `outsideAgents` — enabled canonical outside-agent IDs (`<runner>:<family>`). Migrate legacy `outside-agents.conf` without probing via `outside-agent.sh init --migrate`; the legacy file remains in place and is read whenever `outsideAgents` is absent.
- `outsideAgentScopes` — mandatory per-repository authorization list (`[{repo, agents, allow}]`) for `outside-agent.sh run` (fails closed when absent or unmatched; `direct:pi` is disallowed); see [Outside agents](outside-agents.md#per-repo-scopes-outsideagentscopes).
- `kiroGateway.mode` — set to `local` **only** on the gateway host and `none` on others; when omitted, an existing `~/.pi/agent/kiro-gateway.state` selects `local`, otherwise `none`.
- `quota` — optional local quota settings (fallback only; Claude and Codex prefer live server headers when available).
- `detected` — `init`'s informational harness paths and versions, without enabling anything.

**Optional — live Codex quota headers in Pi:** Pi's default Codex transport is WebSocket, which does not emit quota headers (Codex quota then comes from Codex CLI session logs). To capture Codex headers from Pi responses too, set `"transport": "sse"` in `~/.pi/agent/settings.json`:

```bash
python3 -c '
import json, os, pathlib
p = pathlib.Path(os.environ.get("PI_CODING_AGENT_DIR") or pathlib.Path.home() / ".pi/agent") / "settings.json"
d = json.loads(p.read_text()) if p.exists() else {}
d["transport"] = "sse"
p.write_text(json.dumps(d, indent=2) + "\n")
'
```

## Credentials and runtime state

Credentials live under the neutral `common.agents` namespace (macOS Keychain, libsecret or `~/.pi/agent/credentials.json`), never under a repo name, so renaming this repo later needs no migration. Every script reads and writes them through `scripts/credentials/credstore.py`, reached as `~/.pi/agent/bin/agent-cred` (`get|put|delete|list|migrate`; sync-host links it). Reads fall back to the legacy `agent-skills-setup:` namespace only when the new name is not found; writes use the new name only. `agent-cred migrate` (add `--apply`, and `--include-keychain` for Keychain items, which can raise an approval prompt; `--item SLUG:ACCOUNT` for libsecret, which cannot be listed) copies legacy items to the new name and never deletes them. A Keychain secret must be ASCII; newlines and very long values are passed on the command line instead of stdin.

Runtime state lives under `~/.pi/agent` (`config.sh`, `host-local.json`, legacy `outside-agents.conf`, `credentials.json`, `venv/`, `state/`). Sync handles the rest of the setup:
- `legacy-runtime` copies `config.sh`, `outside-agents.conf`, `credentials.json` (merged key by key) and `kiro-gateway.state` from a retired `~/.agent-skills-setup` once. It never overwrites or deletes, and it does not run again after a clean pass, so an `agent-cred delete` is not undone by a later sync.
- `runtime-venv` builds `~/.pi/agent/venv` from `requirements-runtime.txt` (the SDKs polish-input needs). It needs network, so it is skipped by Pi's startup auto-sync (`--no-install-packages`) and runs under `setup-host.sh`, `/workflow-sync apply` and `update-all.sh`. Set `H2_WORKFLOW_SKIP_RUNTIME_VENV=1` on offline hosts.
- Outside agents are probed by `bash "$W/scripts/outside-agent.sh" init` and saved to `host-local.json`; `setup-host.sh` only prints the init hint when neither `host-local.json` `outsideAgents` nor legacy `outside-agents.conf` is present.

## Uninstall

Remove h2-workflow's host changes (shell fence, `workflow-env.sh`, Claude/Codex/agy hooks, managed symlinks, sync state). User-owned files such as `settings.json`, `langfuse.env`, and `host-local.json` are kept and listed:

```bash
W="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/git/github.com/herocwhsu/h2-workflow"
bash "$W/scripts/setup-host.sh" --uninstall --check   # preview
bash "$W/scripts/setup-host.sh" --uninstall
pi remove git:github.com/herocwhsu/h2-workflow        # drop the Pi package itself
```

Uninstall leaves a tombstone in `h2-workflow-sync-state.json` so Pi's startup auto-sync does not re-apply the host files. To use h2-workflow again, follow [New host setup](#new-host-setup) (or run `python3 "$W/scripts/sync-host.py" --apply` / `/workflow-sync apply` if the Pi package is still installed). Uninstall removes only hooks whose command points into a h2-workflow checkout, only symlinks that point at h2-workflow files, and `workflow-env.sh` only when it carries the h2-workflow header; anything else is kept and reported as a warning (exit code 1).

## Notes

- **Zero hardcoded secrets:** `scripts/sync-host.py` (called by `setup-host.sh` and `host-sync.ts`) writes `~/.pi/agent/models.json` using `!agent-cred get kiro-gateway proxy-key` (the credential store), or `$KIRO_PROXY_KEY`, and never touches `~/.pi/agent/langfuse.env` or `~/.pi/agent/auth.json`.
- **Idempotent host sync:** CLI hook sync only upserts managed entries for CLIs already present on the host, preserving all other hooks; shell rc sync writes one `# >>> h2-workflow env >>>` fence sourcing `~/.pi/agent/workflow-env.sh` with `${VAR:-default}` so explicit user overrides win.
- **Subagents skip `polish-input`:** Child `pi` processes spawned by `subagent` automatically set `POLISH_DISABLE=1`.
