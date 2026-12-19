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

export interface SubagentCatalog {
	tiers: Record<string, string[]>;
	providerOrder: string[];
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
		if (fresh.length === 0) return;
		// Re-read: another session may have recorded marks since this one loaded.
		const latest = readHostModels(this.deps.file) ?? this.data;
		this.data = applyProbe(fresh, inventoryFingerprint(this.deps.sessionInventory), this.deps.now(), latest);
		writeHostModels(this.deps.file, this.data);
	}

	usable(): string[] {
		return this.data ? usableModels(this.data, this.deps.now()) : [...this.deps.sessionInventory];
	}

	probedAt(): string | undefined {
		return this.data?.probedAt;
	}

	/** Explicit `model:` lists win; otherwise the tier's models this host can use. */
	candidatesFor(agent: { models?: string[]; tier?: string }): string[] | undefined {
		if (agent.models && agent.models.length > 0) return agent.models;
		if (!agent.tier) return undefined;
		return tierCandidates(this.deps.catalog.tiers[agent.tier] ?? [], this.deps.catalog.providerOrder, this.usable());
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
		writeHostModels(this.deps.file, this.data);
		if (opts.reprobe) await this.probe();
	}
}
