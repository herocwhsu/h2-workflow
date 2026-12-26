# Host setup

Run `update-all.sh` from the installed h2-workflow package, not a development checkout. Implicit `sync-host.py --apply` refuses a different checkout; pass `--repo-dir` explicitly to override. Configure `kiroGateway.mode` as `local` only on the gateway host and `none` on others; when omitted, the agent directory's `kiro-gateway.state` determines the mode., credentials and uninstall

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
- Outside agents are probed by `bash scripts/outside-agent.sh init` and saved to `host-local.json`; `setup-host.sh` may still print a legacy conf hint.

## Host-local v2

`host-local.json` preserves `profiles` and unknown keys. Optional `harnesses` flags declare allowed harnesses; `outsideAgents` lists enabled canonical outside-agent IDs; `kiroGateway.mode` is `none` or `local`; `quota` holds quota settings; and `detected` records init's informational harness paths and versions, without enabling anything. Missing harness flags default to allowed. Migrate the legacy conf without probing with `outside-agent.sh init --migrate`; it remains in place and is used whenever `outsideAgents` is absent.

## Notes

- **Zero hardcoded secrets:** `scripts/sync-host.py` (called by `setup-host.sh` and `host-sync.ts`) writes `~/.pi/agent/models.json` using `!agent-cred get kiro-gateway proxy-key` (the credential store), or `$KIRO_PROXY_KEY`, and never touches `~/.pi/agent/langfuse.env` or `~/.pi/agent/auth.json`.
- **Idempotent host sync:** CLI hook sync only upserts managed entries for CLIs already present on the host, preserving all other hooks; shell rc sync writes one `# >>> h2-workflow env >>>` fence sourcing `~/.pi/agent/workflow-env.sh` with `${VAR:-default}` so explicit user overrides win.
- **Subagents skip `polish-input`:** Child `pi` processes spawned by `subagent` automatically set `POLISH_DISABLE=1`.
