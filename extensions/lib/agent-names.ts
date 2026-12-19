/** Role names before reviewers were named by review lens instead of model family. */
export const LEGACY_AGENT_NAMES: Readonly<Record<string, string>> = {
	"reviewer-claude": "reviewer-spec",
	"reviewer-codex": "reviewer-edge",
};

export function findAgentByName<T extends { name: string }>(agents: T[], name: string): T | undefined {
	const exact = agents.find((a) => a.name === name);
	if (exact) return exact;
	const renamed = LEGACY_AGENT_NAMES[name];
	return renamed ? agents.find((a) => a.name === renamed) : undefined;
}
