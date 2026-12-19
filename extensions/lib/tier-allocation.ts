/**
 * Candidates for a subagent tier on this host: the tier's model ids in preference
 * order, each offered by every usable provider (preferred providers first).
 */
export function tierCandidates(tierIds: string[], providerOrder: string[], usable: string[]): string[] {
	const rank = (spec: string) => {
		const i = providerOrder.indexOf(spec.slice(0, spec.indexOf("/")));
		return i < 0 ? providerOrder.length : i;
	};
	const out: string[] = [];
	for (const id of tierIds) {
		const offered = usable.filter((s) => s.slice(s.indexOf("/") + 1) === id && !out.includes(s));
		offered.sort((a, b) => rank(a) - rank(b));
		out.push(...offered);
	}
	return out;
}
