/**
 * Reading what `scripts/limits.py` prints. The store, the parser and the jitter
 * live there (shared with outside agents); this side only asks and labels.
 */

export interface RecordResult {
	limited: boolean;
	key?: string;
	kind?: string;
	until?: string;
}

export function parseRecordOutput(stdout: string | undefined): RecordResult {
	try {
		const d = JSON.parse(stdout ?? "") as Record<string, unknown>;
		if (d.limited !== true || typeof d.until !== "string") return { limited: false };
		return { limited: true, key: String(d.key ?? ""), kind: String(d.kind ?? ""), until: d.until };
	} catch {
		return { limited: false };
	}
}

/** `check model:a model:b` → `{ "a": until }` for the blocked ones. */
export function parseCheckOutput(stdout: string | undefined): Record<string, string> {
	try {
		const d = JSON.parse(stdout ?? "") as Record<string, { until?: unknown }>;
		const out: Record<string, string> = {};
		for (const [source, hit] of Object.entries(d)) {
			if (source.startsWith("model:") && typeof hit?.until === "string") out[source.slice("model:".length)] = hit.until;
		}
		return out;
	} catch {
		return {};
	}
}

export interface QuotaRank { band: number; bucket: number }

export function parseQuotaOutput(stdout: string | undefined): Record<string, QuotaRank> {
	try {
		const data = JSON.parse(stdout ?? "") as Record<string, { band?: unknown; bucket?: unknown }>;
		const out: Record<string, QuotaRank> = {};
		for (const [source, entry] of Object.entries(data)) {
			if (source.startsWith("model:") && typeof entry?.band === "number" && typeof entry.bucket === "number") {
				out[source.slice(6)] = { band: entry.band, bucket: entry.bucket };
			}
		}
		return out;
	} catch { return {}; }
}

/** Orders model specs by a `check` output: blocked last, then by quota band, then bucket among healthy ones. */
export function rankByQuota(specs: string[], stdout: string | undefined): string[] {
	const blocked = parseCheckOutput(stdout);
	const quota = parseQuotaOutput(stdout);
	const key = (spec: string) => {
		const { band, bucket } = quota[spec] ?? { band: 0, bucket: 5 };
		return [spec in blocked ? 1 : 0, band, band === 0 ? bucket : 0];
	};
	return [...specs].sort((a, b) => {
		const [x, y] = [key(a), key(b)];
		return x[0] - y[0] || x[1] - y[1] || x[2] - y[2];
	});
}

export function quotaWarning(group: string, entry: { band?: number; usedRatio?: number | null; window?: string; source?: string; at?: string | null }, timeZone?: string): string | undefined {
	if (!(typeof entry.band === "number" && entry.band >= 1) || typeof entry.usedRatio !== "number" || !entry.at || !Number.isFinite(Date.parse(entry.at))) return undefined;
	const time = new Intl.DateTimeFormat("en-GB", { timeZone, hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(new Date(entry.at));
	return `quota: ${group} ${Math.round(entry.usedRatio * 100)}%${entry.window ? ` of ${entry.window}` : ""} (${entry.source ?? "unknown"}, ${time}) — current model is in a demoted group; other providers are preferred for subagents`;
}

export function untilLabel(iso: string, now = new Date(), timeZone?: string): string {
	const t = new Date(iso);
	const parts = (d: Date) =>
		Object.fromEntries(
			new Intl.DateTimeFormat("en-CA", {
				timeZone,
				year: "numeric",
				month: "2-digit",
				day: "2-digit",
				hour: "2-digit",
				minute: "2-digit",
				hourCycle: "h23",
			})
				.formatToParts(d)
				.map((p) => [p.type, p.value]),
		);
	const a = parts(t);
	const b = parts(now);
	const time = `${a.hour}:${a.minute}`;
	return a.year === b.year && a.month === b.month && a.day === b.day ? time : `${a.month}-${a.day} ${time}`;
}
