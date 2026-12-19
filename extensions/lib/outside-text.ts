/**
 * Host-aware text for the outside_agent tool: what this host can run, and what actually ran.
 */

export interface OutsideCapabilities {
	agents: string[];
}

export interface UsedAgent {
	agent: string;
	tier?: string;
	model?: string;
}

export function parseUsedLine(stderr: string): UsedAgent | undefined {
	// outside_agent.py prints it as `[outside-agent] used=<agent> tier=… model=… skipped=…`.
	const line = stderr
		.split("\n")
		.reverse()
		.find((l) => /(?:^|\s)used=\S/.test(l));
	if (!line) return undefined;
	const field = (key: string) => line.match(new RegExp(`(?:^|\\s)${key}=(\\S+)`))?.[1];
	const agent = field("used");
	if (!agent) return undefined;
	return { agent, tier: field("tier"), model: field("model") };
}

export function usedHeader(used: UsedAgent): string {
	const detail = [used.model, used.tier].filter(Boolean).join(", ");
	return `[outside_agent used ${used.agent}${detail ? ` (${detail})` : ""}]`;
}

const FAMILY_LABEL: Record<string, string> = { claude: "claude", gpt: "gpt", openai: "gpt", gemini: "gemini" };

export function describeOutsideAgents(caps: OutsideCapabilities | undefined): string {
	if (!caps || caps.agents.length === 0) {
		return "No outside agents are enabled on this host (see `outside-agent.sh status`).";
	}
	const families = [...new Set(caps.agents.map((a) => FAMILY_LABEL[a.split(":")[1]] ?? a.split(":")[1]))].sort();
	return `Enabled on this host: ${caps.agents.join(", ")} (families: ${families.join(", ")}).`;
}
