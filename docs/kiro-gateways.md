# Kiro gateways: install, update, uninstall

Only the gateway host should set `kiroGateway.mode` to `local` in `host-local.json`; set it to `none` elsewhere. Without an explicit mode, the agent directory's `kiro-gateway.state` selects `local`, otherwise `none`. Provider registration, outside-agent probes and gateway updates require `local`. This setting does not control kiro-acp.

| | `:7788` gateway (`scripts/kiro-gateway/kiro-gateway.sh`) | `:7789` ACP bridge (`scripts/kiro-acp/kiro-acp.sh`) |
|---|---|---|
| Runs as | Docker container `kiro-gateway` | background `uv run main.py` in `~/.pi/agent/kiro-acp` |
| Install | `init` | `install` (needs `uv`) |
| Update | `update`; recreates the container when the image or `~/.env.kiro-gateway` changed | `update` (pulls before stopping) |
| Stop / start | `stop` / `start` | `stop` / `start`, `status` |
| Uninstall | `uninstall` | `uninstall` |
| Left behind | proxy key in the credential store (Keychain, `secret-tool` or `credentials.json`), shell aliases, `~/kiro-gateway-logs`, `~/.hermes/.env` key | proxy key in the credential store |

`kiro-acp` is experimental and kept only for A/B comparison (`bridge:acp` vs `bridge:http-gateway` in Langfuse). The bridge drops the Claude Code or Codex tools, skills and MCP definitions that the client sends, so a `kiro-acp` run behaves like `kiro-cli` with extra hops. For review and investigate use `kiro-cli:*`; for work that needs the full Claude Code harness use `kiro-gw:*`. Remove the path if the A/B shows no benefit. `:7789` is not started at boot; start it when you want ACP A/B runs. Its tools are denied (`ACP_TRUST_TOOLS=false`), and every request opens a fresh session with the full transcript and no prompt cache, so use it for short read-only checks, not long interactive sessions.
