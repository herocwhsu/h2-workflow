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
