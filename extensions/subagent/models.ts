/** Which model a subagent runs on: candidates per agent, resolution against this host, usage-limit notes. */

import type { ThinkingLevel } from "@earendil-works/pi-agent-core";
import type { ExtensionContext } from "@earendil-works/pi-coding-agent";
import { untilLabel } from "../lib/limits-client.ts";
import type { ModelPick } from "../lib/model-family.ts";
import type { HostAllocation } from "../lib/subagent-allocation.ts";
import type { AgentConfig } from "./agents.ts";

export type ModelRegistryLike = Pick<ExtensionContext["modelRegistry"], "getAvailable" | "find" | "hasConfiguredAuth">;

export interface DispatchDefaults {
	model?: string;
	thinkingLevel?: ThinkingLevel;
	resolveModel?: (candidates?: string[]) => string | undefined;
	/** What this host can run; when set, models are allocated from it. */
	allocation?: HostAllocation;
}

export function resolveOneModel(defaults: DispatchDefaults): (spec: string) => string | undefined {
	if (defaults.allocation) {
		const allocation = defaults.allocation;
		return (spec) => allocation.resolve(spec);
	}
	return (spec) => (defaults.resolveModel ? defaults.resolveModel([spec]) : spec);
}

export function candidatesOf(defaults: DispatchDefaults, agent: AgentConfig | undefined): string[] | undefined {
	if (!agent) return undefined;
	return defaults.allocation ? defaults.allocation.candidatesFor(agent) : agent.models;
}

/** A pick that skipped usage-limited candidates says which and until when. */
export function noteSkips(pick: ModelPick, allocation: HostAllocation | undefined, agent: AgentConfig | undefined): ModelPick {
	if (!allocation || !agent) return pick;
	const skipped = allocation.skippedFor(agent);
	const specs = Object.keys(skipped).filter((s) => s !== pick.model);
	if (specs.length === 0) return pick;
	const notes = Object.fromEntries(specs.map((s) => [s, `rate-limited until ${untilLabel(skipped[s])}`]));
	return {
		...pick,
		fallback: true,
		retriedAfter: [...(pick.retriedAfter ?? []), ...specs],
		failureNotes: { ...pick.failureNotes, ...notes },
	};
}

/** Every candidate and the session model are usage-limited: say so instead of running anyway. */
export function limitedOut(defaults: DispatchDefaults, pick: ModelPick): string | undefined {
	const allocation = defaults.allocation;
	const skipped = pick.retriedAfter ?? [];
	if (!allocation || skipped.length === 0) return undefined;
	const sessionUntil = defaults.model ? allocation.blockedUntil(defaults.model) : undefined;
	if (defaults.model && !sessionUntil) return undefined;
	const untils = skipped.map((s) => allocation.blockedUntil(s)).filter((u): u is string => !!u);
	if (sessionUntil) untils.push(sessionUntil);
	const earliest = untils.sort((a, b) => Date.parse(a) - Date.parse(b))[0];
	return `All candidate models are usage-limited${earliest ? `; earliest reset ${untilLabel(earliest)}` : ""}. Not started.`;
}

export function resolveCandidateModel(
	candidates: string[] | undefined,
	registry: ModelRegistryLike,
): string | undefined {
	if (!candidates || candidates.length === 0) return undefined;
	const available = registry.getAvailable();
	for (const raw of candidates) {
		const spec = raw.trim();
		if (!spec) continue;
		const slash = spec.indexOf("/");
		if (slash > 0) {
			const provider = spec.slice(0, slash);
			const id = spec.slice(slash + 1);
			const exact = registry.find(provider, id);
			if (exact && registry.hasConfiguredAuth(exact)) {
				return `${exact.provider}/${exact.id}`;
			}
		}
		const match = available.find(
			(m) =>
				`${m.provider}/${m.id}`.toLowerCase() === spec.toLowerCase() ||
				m.id.toLowerCase() === spec.toLowerCase(),
		);
		if (match) return `${match.provider}/${match.id}`;
	}
	return undefined;
}
