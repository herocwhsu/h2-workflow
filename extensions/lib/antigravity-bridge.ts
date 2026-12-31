/**
 * System-prompt bridge notes for Pi sessions running on the `antigravity` provider.
 *
 * `pi-agy-provider` strips Pi's `<tools>` inventory and currently exposes non-core
 * extension tools (`outside_agent`, `subagent`) as lazy MCP tools (`pi__outside_agent`,
 * `pi__subagent`) behind `call_mcp_tool`, subject to Antigravity's ~3-minute MCP
 * tool-call timeout. Injecting concise sections via `before_agent_start` makes them
 * discoverable without affecting native Pi providers.
 */

import { describeOutsideAgents, type OutsideCapabilities } from "./outside-text.ts";

export function isAntigravityProvider(provider?: string): boolean {
	return (provider ?? "").trim().toLowerCase() === "antigravity";
}

function shellArg(value: string): string {
	return /^[A-Za-z0-9_./:-]+$/.test(value) ? value : `'${value.replace(/'/g, "'\\''")}'`;
}

export interface OutsideAgentSectionInput {
	host?: OutsideCapabilities;
	scriptPath: string;
	from: string;
}

export function antigravityOutsideAgentSection({ host, scriptPath, from }: OutsideAgentSectionInput): string {
	const cmd = `nohup sh -c 'bash "$1" run --purpose review --from "$2" --cwd "$3" --prompt-file "$4/prompt.txt"; echo "EXIT=$?"' _ ${shellArg(scriptPath)} ${shellArg(from)} "$PWD" "$dir" > "$dir/out.txt" 2>&1 & echo $! > "$dir/pid"`;
	return [
		"If `pi__outside_agent` is not in your direct tool declarations, it is bridged as a lazy MCP tool on the `pi-*` server (read its schema under `~/.gemini/antigravity-cli/mcp/<server>/pi__outside_agent.json` and call via `call_mcp_tool`).",
		describeOutsideAgents(host),
		`Antigravity enforces a ~3-minute MCP tool-call timeout across bridged tools (including \`pi__outside_agent\` and \`pi__bash\`). Prefer keeping review scopes focused so \`pi__outside_agent\` finishes within 3 minutes; for longer runs, create a private per-run directory (\`dir=$(mktemp -d)\`), write the prompt to \`$dir/prompt.txt\` via \`pi__write\` (never interpolate raw prompt text into shell quotes), and launch detached: \`${cmd}\` (swap \`--purpose\` or add \`--allow-exec\` as needed), then poll \`$dir/pid\` until exit and read \`$dir/out.txt\`. Never silently fall back to same-family reviewers without reporting it.`,
	].join("\n");
}

export function antigravitySubagentSection(roles: readonly string[]): string {
	const roleLine = roles.length > 0 ? `Available roles: ${roles.join(", ")}. ` : "";
	return [
		"If `pi__subagent` is not in your direct tool declarations, it is bridged as a lazy MCP tool on the `pi-*` server (read its schema under `~/.gemini/antigravity-cli/mcp/<server>/pi__subagent.json` and call via `call_mcp_tool`).",
		`${roleLine}Supports single (\`agent\` + \`task\`), parallel (\`tasks\`), and sequential (\`chain\`) modes.`,
		"Antigravity enforces a ~3-minute MCP tool-call timeout: pass the diff, acceptance criteria, and already-run test output upfront so each call finishes quickly; if a review hits the timeout, split scopes or run `outside-agent.sh` detached with `--prompt-file`.",
	].join("\n");
}
