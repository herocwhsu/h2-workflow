/**
 * Allocates subagent models from what this host can actually run, instead of fixed
 * per-agent lists. Backed by the host-models cache file; probes (a fresh
 * `pi --list-models`) only when the file is missing, the session's inventory
 * changed, or a model failed at run time.
 */

import {
	applyProbe,
	type HostModels,
	inventoryFingerprint,
	markUnusable,
	needsProbe,
	parseListModels,
	readHostModels,
	usableModels,
	writeHostModels,
} from "./host-models.ts";
import { tierCandidates } from "./tier-allocation.ts";
import type { QuotaRank } from "./limits-client.ts";

export interface SubagentCatalog {
	tiers: Record<string, string[]>;
	providerOrder: string[];
	/** Name fragments per tier, for hosts that have none of the tier's listed model ids. */
	tierPatterns?: Record<string, string[]>;
	/** `provider/id` globs used only after every other candidate (e.g. a small separate quota). */
	lowPriority?: string[];
}

export interface AllocationDeps {
	file: string;
	/** `provider/id` of every model this session's registry considers available. */
	sessionInventory: string[];
	/** stdout of a fresh `pi --list-models`, or undefined when it could not run. */
	listModels: () => Promise<string | undefined>;
	now: () => string;
	catalog: SubagentCatalog;
}

export class HostAllocation {
	private readonly deps: AllocationDeps;
	private data: HostModels | undefined;
	/** Usage limits from limits.json: model → until. */
	private blocked: Record<string, string> = {};
	private quota: Record<string, QuotaRank> = {};
	/** Why this dispatch could not check usage limits, if it could not. */
	limitsError: string | undefined;

	private constructor(deps: AllocationDeps, data: HostModels | undefined) {
		this.deps = deps;
		this.data = data;
	}

	static async load(deps: AllocationDeps): Promise<HostAllocation> {
		const alloc = new HostAllocation(deps, readHostModels(deps.file));
		if (needsProbe(alloc.data, inventoryFingerprint(deps.sessionInventory))) await alloc.probe();
		return alloc;
	}

	private async probe(): Promise<void> {
		const out = await this.deps.listModels();
		const fresh = out ? parseListModels(out) : [];
		const inventory = inventoryFingerprint(this.deps.sessionInventory);
		// Re-read: another session may have recorded marks since this one loaded.
		const latest = readHostModels(this.deps.file) ?? this.data;
		if (fresh.length === 0) {
			// Remember the failure for this inventory, or every dispatch would wait on it again.
			this.data = { ...applyProbe(this.deps.sessionInventory, inventory, this.deps.now(), latest), probeFailed: true };
		} else {
			this.data = applyProbe(fresh, inventory, this.deps.now(), latest);
		}
		this.save();
	}

	/** The cache is best-effort: an unwritable state dir must not stop subagents. */
	private save(): void {
		if (!this.data) return;
		try {
			writeHostModels(this.deps.file, this.data);
		} catch {
			// keep the in-memory result for this session
		}
	}

	usable(): string[] {
		const all = this.data ? usableModels(this.data, this.deps.now()) : [...this.deps.sessionInventory];
		return all.filter((s) => !this.blockedUntil(s));
	}

	block(limits: Record<string, string>): void {
		this.blocked = { ...this.blocked, ...limits };
	}

	setQuota(quota: Record<string, QuotaRank>): void {
		this.quota = { ...this.quota, ...quota };
	}

	blockedUntil(spec: string): string | undefined {
		const until = this.blocked[spec];
		return until && Date.parse(until) > Date.parse(this.deps.now()) ? until : undefined;
	}

	probedAt(): string | undefined {
		return this.data?.probedAt;
	}

	/** Explicit `model:` lists win; otherwise the tier's models this host can use. */
	candidatesFor(agent: { models?: string[]; tier?: string }): string[] | undefined {
		if (agent.models && agent.models.length > 0) return agent.models;
		if (!agent.tier) return undefined;
		const specs = this.tierModels(agent.tier, this.usable());
		const rank = (spec: string) => this.quota[spec] ?? { band: 0, bucket: 5 };
		specs.sort((a, b) => rank(a).band - rank(b).band || (rank(a).band === 0 ? rank(a).bucket - rank(b).bucket : 0));
		return this.lastIfLowPriority(specs);
	}

	private lastIfLowPriority(specs: string[]): string[] {
		const globs = (this.deps.catalog.lowPriority ?? []).map(
			(g) => new RegExp(`^${g.split("*").map((p) => p.replace(/[.+?^${}()|[\]\\]/g, "\\$&")).join(".*")}$`),
		);
		const low = (s: string) => globs.some((re) => re.test(s));
		return [...specs.filter((s) => !low(s)), ...specs.filter(low)];
	}

	private tierModels(tier: string, pool: string[]): string[] {
		const { tiers, providerOrder, tierPatterns } = this.deps.catalog;
		const listed = tierCandidates(tiers[tier] ?? [], providerOrder, pool);
		if (listed.length > 0) return listed;
		const lower = (list: string[] | undefined) => (list ?? []).map((p) => p.toLowerCase());
		const own = lower(tierPatterns?.[tier]);
		// `gpt-5` must not pull `gpt-5-mini` into the strong tier: fragments of the tiers listed
		// after this one (smaller models) exclude; earlier tiers' fragments do not.
		const order = Object.keys(tierPatterns ?? {});
		const others = order.slice(order.indexOf(tier) + 1).flatMap((t) => lower(tierPatterns?.[t]));
		const idOf = (s: string) => s.slice(s.indexOf("/") + 1).toLowerCase();
		// Whole name parts only: `mini` must not match inside `gemini`, nor `lite` inside `satellite`.
		const escape = (p: string) => p.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
		const has = (id: string, p: string) => new RegExp(`(^|[-._/])${escape(p)}($|[-._/\\d])`).test(id);
		const out: string[] = [];
		for (const p of own) {
			const hits = pool.filter((s) => has(idOf(s), p) && !others.some((o) => has(idOf(s), o)) && !out.includes(s));
			out.push(...tierCandidates([...new Set(hits.map((s) => s.slice(s.indexOf("/") + 1)))], providerOrder, hits));
		}
		return out;
	}

	/** Candidates skipped only because of a usage limit, with their `until`, for honest labels. */
	skippedFor(agent: { models?: string[]; tier?: string }): Record<string, string> {
		const all = this.data ? usableModels(this.data, this.deps.now()) : [...this.deps.sessionInventory];
		const ordered =
			agent.models && agent.models.length > 0
				? agent.models.map((m) => (m.includes("/") ? m : all.find((s) => s.endsWith(`/${m}`)) ?? m))
				: agent.tier
					? this.tierModels(agent.tier, all)
					: [];
		const out: Record<string, string> = {};
		for (const spec of ordered) {
			const until = this.blockedUntil(spec);
			if (until) out[spec] = until;
		}
		return out;
	}

	resolve(spec: string): string | undefined {
		const usable = this.usable();
		if (usable.includes(spec)) return spec;
		if (spec.includes("/")) return undefined;
		return usable.find((s) => s.slice(s.indexOf("/") + 1) === spec);
	}

	/** `reprobe` when the model may simply be gone (not found); not for auth or key errors. */
	async markUnusable(spec: string, reason: string, opts: { reprobe: boolean }): Promise<void> {
		const inventory = inventoryFingerprint(this.deps.sessionInventory);
		const onDisk = readHostModels(this.deps.file);
		const base =
			(onDisk && onDisk.inventory === inventory ? onDisk : undefined) ??
			this.data ??
			applyProbe(this.deps.sessionInventory, inventory, this.deps.now());
		this.data = markUnusable(base, spec, reason, this.deps.now());
		this.save();
		if (opts.reprobe) await this.probe();
	}
}
