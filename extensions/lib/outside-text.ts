/**
 * Host-aware text for the outside_agent tool: what this host can run, and what actually ran.
 */

export interface OutsideCapabilities {
	agents: string[];
	families?: string[];
	capabilities?: Record<string, string[]>;
}

export interface UsedAgent {
	agent: string;
	tier?: string;
	model?: string;
	family?: string;
	sameFamily?: "true" | "false" | "unknown";
	source?: string;
	skipped?: string;
}

export function parseUsedLine(stderr: string): UsedAgent | undefined {
	// outside_agent.py prints `[outside-agent] used=<agent> [tier=…] [model=…] [family=…] [same_family=…] [source=…] skipped=…`.
	const line = stderr
		.split("\n")
		.reverse()
		.find((l) => /(?:^|\s)used=\S/.test(l));
	if (!line) return undefined;
	const field = (key: string) => line.match(new RegExp(`(?:^|\\s)${key}=(\\S+)`))?.[1];
	const agent = field("used");
	if (!agent) return undefined;
	const family = field("family");
	const rawSame = field("same_family");
	const sameFamily = rawSame === "true" || rawSame === "false" || rawSame === "unknown" ? rawSame : undefined;
	const source = agent === "direct:pi" ? line.match(/(?:^|\s)source=(.*?)\s+skipped=/)?.[1] : undefined;
	const skippedRaw = line.match(/(?:^|\s)skipped=(.+)$/)?.[1]?.trim();
	const skipped = skippedRaw && skippedRaw !== "-" ? skippedRaw : undefined;
	return {
		agent,
		tier: field("tier"),
		model: field("model"),
		...(family ? { family } : {}),
		...(sameFamily ? { sameFamily } : {}),
		...(source ? { source } : {}),
		...(skipped ? { skipped } : {}),
	};
}

export function usedHeader(used: UsedAgent): string {
	const warning =
		used.sameFamily === "true"
			? "WARNING: same model family as caller"
			: used.sameFamily === "unknown"
				? "WARNING: model family diversity unverified"
				: undefined;
	const detail = [
		used.model,
		used.tier === "-" && used.agent === "direct:pi" ? undefined : used.tier,
		used.family,
		used.source ? `source: ${used.source}` : undefined,
		warning,
		used.skipped ? `skipped: ${used.skipped}` : undefined,
	]
		.filter(Boolean)
		.join(", ");
	return `[outside_agent used ${used.agent}${detail ? ` (${detail})` : ""}]`;
}

const FAMILY_LABEL: Record<string, string> = { claude: "claude", gpt: "gpt", openai: "gpt", gemini: "gemini" };

export function describeOutsideAgents(caps: OutsideCapabilities | undefined): string {
	if (!caps || caps.agents.length === 0) {
		return "No outside agents are enabled on this host (see `outside-agent.sh status`).";
	}
	const families = [...new Set(caps.families ?? caps.agents.map((a) => FAMILY_LABEL[a.split(":")[1]] ?? a.split(":")[1]))].sort();
	const base = `Enabled on this host: ${caps.agents.join(", ")} (families: ${families.join(", ")}).`;
	const noGit = caps.capabilities ? caps.agents.filter((a) => caps.capabilities?.[a] && !caps.capabilities[a].includes("git_read")) : [];
	if (noGit.length === 0) return base;
	return `${base} Agents without git in plain review: ${noGit.join(", ")} (files and grep only; put the diff in the prompt, or pass needs: ["git_read"] to route around them). Runtime scope can narrow this further.`;
}
