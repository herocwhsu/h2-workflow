/**
 * Model family detection and cross-family model picking for subagents.
 * Dependency-free so it can be unit tested with `node --test`.
 */

export type ModelFamily = "claude" | "gpt" | "gemini" | "other";

export function modelFamily(spec: string | undefined): ModelFamily {
	const s = (spec ?? "").toLowerCase();
	const slash = s.lastIndexOf("/");
	const provider = slash >= 0 ? s.slice(0, slash) : "";
	const id = slash >= 0 ? s.slice(slash + 1) : s;
	// The model id decides first: gateways and multi-model providers carry other families.
	if (/claude|opus|sonnet|haiku/.test(id)) return "claude";
	if (/gemini/.test(id)) return "gemini";
	if (/gpt|codex|(^|[/-])o\d/.test(id)) return "gpt";
	if (/claude|anthropic/.test(provider)) return "claude";
	if (/gemini|google|antigravity|agy/.test(provider)) return "gemini";
	if (/gpt|openai|codex/.test(provider)) return "gpt";
	return "other";
}

export interface ModelRequest {
	candidates?: string[];
	/** Tasks flagged crossFamily in one dispatch try to land on distinct families. */
	crossFamily?: boolean;
}

export interface ModelPick {
	/** Resolved `provider/id`, or undefined to inherit the session model. */
	model: string | undefined;
	family: ModelFamily;
	/** The first candidate was not used. */
	fallback: boolean;
	/** crossFamily task that could only get a family another crossFamily task already has. */
	collision: boolean;
	/** Single/chain crossFamily task that landed on the same concrete family as the caller session. */
	sameAsSession?: boolean;
	/** Models tried first that this host could not use. */
	retriedAfter?: string[];
	/** Why each of `retriedAfter` was skipped (default "unavailable"). */
	failureNotes?: Record<string, string>;
}

export function pickModels(
	requests: ModelRequest[],
	resolve: (spec: string) => string | undefined,
	sessionModel?: string,
): ModelPick[] {
	const prepared = requests.map((req) => {
		const candidates = (req.candidates ?? []).map((c) => c.trim()).filter(Boolean);
		const usable: string[] = [];
		for (const c of candidates) {
			const r = resolve(c);
			if (r && !usable.includes(r)) usable.push(r);
		}
		const firstChoice = candidates.length > 0 ? resolve(candidates[0]) : undefined;
		const families = new Set(usable.length > 0 ? usable.map(modelFamily) : [modelFamily(sessionModel)]);
		return { req, candidates, usable, firstChoice, familyCount: families.size };
	});
	const picks: ModelPick[] = new Array(requests.length);
	const taken = new Set<ModelFamily>();
	const rawSessionFamily = sessionModel ? modelFamily(sessionModel) : undefined;
	const avoidSession = rawSessionFamily && rawSessionFamily !== "other" ? rawSessionFamily : undefined;
	// Most constrained first: with two crossFamily tasks, order cannot cause an avoidable shared family.
	const crossOrder = prepared
		.map((p, i) => ({ p, i }))
		.filter(({ p }) => p.req.crossFamily)
		.sort((a, b) => a.p.familyCount - b.p.familyCount || a.i - b.i);
	for (const { p, i } of crossOrder) {
		if (p.usable.length === 0) {
			const family = modelFamily(sessionModel);
			picks[i] = { model: undefined, family, fallback: p.candidates.length > 0, collision: taken.has(family) };
			taken.add(family);
			continue;
		}
		const distinct =
			(avoidSession ? p.usable.find((m) => !taken.has(modelFamily(m)) && modelFamily(m) !== avoidSession) : undefined) ??
			p.usable.find((m) => !taken.has(modelFamily(m)));
		const model = distinct ?? p.usable[0];
		taken.add(modelFamily(model));
		picks[i] = { model, family: modelFamily(model), fallback: model !== p.firstChoice, collision: !distinct };
	}
	prepared.forEach((p, i) => {
		if (p.req.crossFamily) return;
		const model = p.usable[0];
		picks[i] = model
			? { model, family: modelFamily(model), fallback: model !== p.firstChoice, collision: false }
			: { model: undefined, family: modelFamily(sessionModel), fallback: p.candidates.length > 0, collision: false };
	});
	return picks;
}

/**
 * Next candidate after `failed` models were unusable. Prefers the same family, then any
 * family not in `avoid` (held by other cross-family tasks) and distinct from `avoidSession`
 * when given, then any free family; flags a collision otherwise.
 */
export function pickRetry(
	candidates: string[] | undefined,
	failed: string[],
	resolve: (spec: string) => string | undefined,
	preferFamily: ModelFamily,
	avoid: ModelFamily[] = [],
	notes: Record<string, string> = {},
	avoidSession?: ModelFamily,
): ModelPick | undefined {
	const usable: string[] = [];
	for (const c of candidates ?? []) {
		const r = resolve(c.trim());
		if (r && !failed.includes(r) && !usable.includes(r)) usable.push(r);
	}
	const free = (m: string) => !avoid.includes(modelFamily(m));
	const nonSession = avoidSession && avoidSession !== "other" ? (m: string) => modelFamily(m) !== avoidSession : undefined;
	const model =
		usable.find((m) => modelFamily(m) === preferFamily && free(m)) ??
		(nonSession ? usable.find((m) => free(m) && nonSession(m)) : undefined) ??
		usable.find(free) ??
		usable[0];
	if (!model) return undefined;
	const family = modelFamily(model);
	return {
		model,
		family,
		fallback: true,
		collision: avoid.includes(family),
		retriedAfter: [...failed],
		failureNotes: { ...notes },
	};
}

export function markSameAsSession(
	pick: ModelPick,
	crossFamily: boolean | undefined,
	sessionModel: string | undefined,
): ModelPick {
	if (!crossFamily) return pick;
	const sessionFamily = modelFamily(sessionModel);
	const resolvedFamily = pick.model ? pick.family : sessionFamily;
	if (sessionFamily !== "other" && resolvedFamily === sessionFamily) {
		return { ...pick, sameAsSession: true };
	}
	return pick;
}

export function formatModelLabel(agent: string, pick: ModelPick, sessionModel?: string): string {
	const model = pick.model ?? sessionModel ?? "(session default)";
	const notes: string[] = [pick.model ? pick.family : modelFamily(sessionModel)];
	if (!pick.model) {
		notes.push("session default");
		if (pick.fallback) notes.push("fallback");
	} else if (pick.fallback) {
		notes.push("fallback");
	}
	if (pick.collision) notes.push("same family as another cross-family task");
	if (pick.sameAsSession) notes.push("same family as session");
	for (const m of pick.retriedAfter ?? []) notes.push(`${m} ${pick.failureNotes?.[m] ?? "unavailable"}`);
	return `${agent} → ${model} [${notes.join(", ")}]`;
}
