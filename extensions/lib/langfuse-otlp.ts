/** OTLP payload builder and Langfuse HTTP response inspection helpers. */

import { randomUUID } from "node:crypto";

export interface IngestionEvent {
	id: string;
	type: string;
	timestamp: string;
	body: Record<string, unknown>;
}

export interface OtlpTraceContext {
	name?: string;
	sessionId?: string;
	tags?: string[];
}

export interface IngestionCheckResult {
	error: string | null;
	retryEvents: IngestionEvent[];
	droppedCount: number;
}

export interface OtlpCheckResult {
	error: string | null;
	retryable: boolean;
	rejectedCount: number;
}

export function toHexId(raw: unknown, len: number): string {
	const clean = String(raw ?? "")
		.toLowerCase()
		.replace(/[^0-9a-f]/g, "");
	if (clean.length >= len) return clean.slice(0, len);
	return (clean + randomUUID().replace(/-/g, "")).slice(0, len);
}

export function isoToUnixNano(iso: unknown): string {
	const ms = typeof iso === "string" ? Date.parse(iso) : NaN;
	const safeMs = Number.isFinite(ms) ? ms : Date.now();
	return String(BigInt(Math.trunc(safeMs)) * 1_000_000n);
}

export function otlpAttr(key: string, value: unknown): Record<string, unknown> | null {
	if (value === undefined || value === null) return null;
	if (typeof value === "boolean") return { key, value: { boolValue: value } };
	if (typeof value === "number" && Number.isFinite(value)) {
		return Number.isInteger(value)
			? { key, value: { intValue: String(value) } }
			: { key, value: { doubleValue: value } };
	}
	if (Array.isArray(value)) {
		return {
			key,
			value: {
				arrayValue: {
					values: value.map((v) => ({ stringValue: String(v) })),
				},
			},
		};
	}
	const s = typeof value === "string" ? value : JSON.stringify(value);
	return { key, value: { stringValue: s } };
}

export function isPermanentHttpStatus(status: number): boolean {
	return status === 400 || status === 404 || status === 413 || status === 422;
}

export function inspectIngestionResponse(
	status: number,
	bodyText: string,
	batch: IngestionEvent[],
): IngestionCheckResult {
	if (!bodyText.trim()) return { error: null, retryEvents: [], droppedCount: 0 };
	let parsed: unknown;
	try {
		parsed = JSON.parse(bodyText);
	} catch {
		return {
			error: `Non-JSON response (HTTP ${status}): ${bodyText.slice(0, 120)}`,
			retryEvents: batch,
			droppedCount: 0,
		};
	}
	if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
		return {
			error: `Invalid ingestion response object (HTTP ${status}): ${bodyText.slice(0, 120)}`,
			retryEvents: batch,
			droppedCount: 0,
		};
	}
	if ("errors" in parsed) {
		const errors = (parsed as { errors?: unknown }).errors;
		if (errors !== undefined && errors !== null) {
			if (!Array.isArray(errors)) {
				return {
					error: `HTTP ${status}: invalid ingestion errors field: ${JSON.stringify(errors).slice(0, 120)}`,
					retryEvents: batch,
					droppedCount: 0,
				};
			}
			if (errors.length > 0) {
				const error = `HTTP ${status}: ${errors.length} ingestion error(s): ${JSON.stringify(errors[0]).slice(0, 200)}`;
				const byId = new Set(batch.map((e) => e.id));
				const retryIds = new Set<string>();
				const permanentIds = new Set<string>();
				let unmapped = false;
				let allPermanent = true;
				for (const item of errors) {
					const obj = item && typeof item === "object" && !Array.isArray(item)
						? (item as { id?: unknown; status?: unknown })
						: null;
					const itemStatus = typeof obj?.status === "number" ? obj.status : undefined;
					const perm = itemStatus !== undefined && isPermanentHttpStatus(itemStatus);
					if (!perm) allPermanent = false;
					if (typeof obj?.id === "string" && byId.has(obj.id)) {
						if (perm) permanentIds.add(obj.id);
						else retryIds.add(obj.id);
					} else {
						unmapped = true;
					}
				}
				if (!unmapped) {
					const retryEvents = batch.filter((e) => retryIds.has(e.id));
					let droppedCount = 0;
					for (const id of permanentIds) {
						if (!retryIds.has(id)) droppedCount += 1;
					}
					return { error, retryEvents, droppedCount };
				}
				return allPermanent
					? { error, retryEvents: [], droppedCount: batch.length }
					: { error, retryEvents: batch, droppedCount: 0 };
			}
		}
	}
	return { error: null, retryEvents: [], droppedCount: 0 };
}

export function checkIngestionResponse(status: number, bodyText: string): string | null {
	return inspectIngestionResponse(status, bodyText, []).error;
}

export function inspectOtlpResponse(status: number, bodyText: string): OtlpCheckResult {
	if (!bodyText.trim()) return { error: null, retryable: false, rejectedCount: 0 };
	let parsed: unknown;
	try {
		parsed = JSON.parse(bodyText);
	} catch {
		return { error: `OTLP non-JSON response (HTTP ${status}): ${bodyText.slice(0, 120)}`, retryable: true, rejectedCount: 0 };
	}
	if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
		return { error: `OTLP invalid response object (HTTP ${status}): ${bodyText.slice(0, 120)}`, retryable: true, rejectedCount: 0 };
	}
	if ("partialSuccess" in parsed) {
		const ps = (parsed as { partialSuccess?: unknown }).partialSuccess;
		if (ps !== undefined && ps !== null && (typeof ps !== "object" || Array.isArray(ps))) {
			return { error: `OTLP invalid partialSuccess field: ${JSON.stringify(ps).slice(0, 120)}`, retryable: true, rejectedCount: 0 };
		}
		if (ps && typeof ps === "object" && !Array.isArray(ps) && "rejectedSpans" in ps) {
			const raw = (ps as { rejectedSpans?: unknown; errorMessage?: unknown }).rejectedSpans;
			if (raw !== undefined && raw !== null) {
				let rejected: number;
				if (typeof raw === "number") {
					rejected = raw;
				} else if (typeof raw === "string" && /^\d+$/.test(raw.trim())) {
					rejected = Number(raw.trim());
				} else {
					return { error: `OTLP invalid rejectedSpans value: ${String(raw)}`, retryable: true, rejectedCount: 0 };
				}
				if (!Number.isInteger(rejected) || rejected < 0) {
					return { error: `OTLP invalid rejectedSpans value: ${String(raw)}`, retryable: true, rejectedCount: 0 };
				}
				if (rejected > 0) {
					const errMsg = (ps as { errorMessage?: unknown }).errorMessage;
					const detail = errMsg ? ` (${String(errMsg)})` : "";
					// Per OTLP/HTTP spec, partialSuccess MUST NOT be retried.
					return {
						error: `OTLP partial failure: ${rejected} span(s) rejected${detail}`,
						retryable: false,
						rejectedCount: rejected,
					};
				}
			}
		}
	}
	return { error: null, retryable: false, rejectedCount: 0 };
}

export function checkOtlpResponse(status: number, bodyText: string): string | null {
	return inspectOtlpResponse(status, bodyText).error;
}

function parseIsoNano(iso: unknown): bigint | null {
	if (typeof iso !== "string") return null;
	const ms = Date.parse(iso);
	if (!Number.isFinite(ms)) return null;
	return BigInt(Math.trunc(ms)) * 1_000_000n;
}

function definedEntries(obj: Record<string, unknown>): Record<string, unknown> {
	const out: Record<string, unknown> = {};
	for (const [k, v] of Object.entries(obj)) {
		if (v !== undefined) out[k] = v;
	}
	return out;
}

function shallowMergeMetadata(prev: unknown, next: unknown): unknown {
	if (prev && typeof prev === "object" && next && typeof next === "object") {
		return { ...(prev as Record<string, unknown>), ...(next as Record<string, unknown>) };
	}
	return next ?? prev;
}

export function buildOtlpPayload(
	events: IngestionEvent[],
	traceContext?: OtlpTraceContext,
): Record<string, unknown> | null {
	const traceMeta = new Map<string, Record<string, unknown>>();
	const traceBounds = new Map<string, { start: bigint; end: bigint }>();
	const recordBound = (rawTid: string, start: bigint | null, end: bigint | null) => {
		const cur = traceBounds.get(rawTid);
		const lo = start ?? end;
		const hi = end ?? start;
		if (lo === null || hi === null) return;
		if (!cur) {
			traceBounds.set(rawTid, { start: lo, end: hi > lo ? hi : lo });
			return;
		}
		if (lo < cur.start) cur.start = lo;
		if (hi > cur.end) cur.end = hi;
	};

	for (const ev of events) {
		if (ev.type === "trace-create") {
			const tid = String(ev.body.id ?? "");
			if (!tid) continue;
			const prev = traceMeta.get(tid) ?? {};
			const metadata = shallowMergeMetadata(prev.metadata, ev.body.metadata);
			traceMeta.set(tid, {
				...prev,
				...definedEntries(ev.body),
				...(metadata !== undefined ? { metadata } : {}),
			});
			const outerNano = parseIsoNano(ev.timestamp);
			const bodyStart = parseIsoNano(ev.body.timestamp);
			const bodyEnd = parseIsoNano(ev.body.endTime);
			if (bodyStart !== null) recordBound(tid, bodyStart, bodyStart);
			if (bodyEnd !== null) recordBound(tid, bodyEnd, bodyEnd);
			if (outerNano !== null) recordBound(tid, outerNano, outerNano);
		}
	}

	type SpanEntry = {
		obsId: string;
		isGen: boolean;
		body: Record<string, unknown>;
		timestamp: string;
		updateTimestamp?: string;
		type: string;
	};
	const childEntries: SpanEntry[] = [];
	const mergedSpans = new Map<string, SpanEntry>();

	for (const ev of events) {
		if (ev.type !== "generation-create" && ev.type !== "span-create" && ev.type !== "span-update") continue;
		const b = ev.body;
		const rawTid = String(b.traceId ?? "");
		if (!rawTid) continue;

		const obsId = String(b.id ?? ev.id);
		if (ev.type === "generation-create") {
			childEntries.push({ obsId, isGen: true, body: b, timestamp: ev.timestamp, type: ev.type });
			continue;
		}

		const key = `${rawTid}\0${obsId}`;
		const existing = mergedSpans.get(key);
		if (!existing) {
			const entry: SpanEntry = {
				obsId,
				isGen: false,
				type: "span-create",
				timestamp: ev.timestamp,
				...(ev.type === "span-update" ? { updateTimestamp: ev.timestamp } : {}),
				body: {
					...b,
					...(b.metadata && typeof b.metadata === "object"
						? { metadata: { ...(b.metadata as Record<string, unknown>) } }
						: {}),
				},
			};
			mergedSpans.set(key, entry);
			childEntries.push(entry);
			continue;
		}

		const prev = existing.body;
		const nextMeta = shallowMergeMetadata(prev.metadata, b.metadata);
		if (ev.type === "span-update") {
			existing.updateTimestamp = ev.timestamp;
			existing.body = {
				...b,
				...prev,
				...(prev.name !== undefined ? { name: prev.name } : {}),
				...(prev.startTime !== undefined ? { startTime: prev.startTime } : {}),
				...(prev.parentObservationId !== undefined ? { parentObservationId: prev.parentObservationId } : {}),
				...(prev.input !== undefined ? { input: prev.input } : {}),
				...(prev.model !== undefined ? { model: prev.model } : {}),
				...(b.endTime !== undefined ? { endTime: b.endTime } : {}),
				...(b.output !== undefined ? { output: b.output } : {}),
				...(b.level !== undefined ? { level: b.level } : {}),
				...(b.statusMessage !== undefined ? { statusMessage: b.statusMessage } : {}),
				...(nextMeta !== undefined ? { metadata: nextMeta } : {}),
			};
		} else {
			existing.timestamp = ev.timestamp;
			existing.body = {
				...prev,
				...b,
				...(prev.endTime !== undefined ? { endTime: prev.endTime } : {}),
				...(prev.output !== undefined ? { output: prev.output } : {}),
				...(prev.level !== undefined ? { level: prev.level } : {}),
				...(prev.statusMessage !== undefined ? { statusMessage: prev.statusMessage } : {}),
				...(shallowMergeMetadata(b.metadata, prev.metadata) !== undefined
					? { metadata: shallowMergeMetadata(b.metadata, prev.metadata) }
					: {}),
			};
		}
	}

	const childSpans: Record<string, unknown>[] = [];
	for (const entry of childEntries) {
		const b = entry.body;
		const rawTid = String(b.traceId ?? "");
		const traceId = toHexId(rawTid, 32);
		const spanId = toHexId(entry.obsId, 16);
		const parentSpanId = b.parentObservationId
			? toHexId(b.parentObservationId, 16)
			: traceMeta.has(rawTid)
				? toHexId(rawTid, 16)
				: undefined;
		const tm = traceMeta.get(rawTid);
		const traceName = tm?.name ?? traceContext?.name;
		const sessionId = tm?.sessionId ?? traceContext?.sessionId;
		const tmTags = Array.isArray(tm?.tags) && tm.tags.length > 0 ? tm.tags : undefined;
		const ctxTags = Array.isArray(traceContext?.tags) && traceContext.tags.length > 0 ? traceContext.tags : undefined;
		const tags = tmTags ?? ctxTags;

		const attrs: Record<string, unknown>[] = [];
		const push = (k: string, v: unknown) => {
			const a = otlpAttr(k, v);
			if (a) attrs.push(a);
		};
		push("langfuse.observation.type", entry.isGen ? "generation" : "span");
		if (traceName) push("langfuse.trace.name", traceName);
		if (sessionId) push("langfuse.session.id", sessionId);
		if (tags) push("langfuse.trace.tags", tags);
		if (b.model) push("langfuse.observation.model.name", b.model);
		if (b.level) push("langfuse.observation.level", b.level);
		if (b.statusMessage) push("langfuse.observation.status_message", b.statusMessage);
		if (b.input !== undefined) push("langfuse.observation.input", b.input);
		if (b.output !== undefined) push("langfuse.observation.output", b.output);
		if (b.usageDetails && typeof b.usageDetails === "object") {
			push("langfuse.observation.usage_details", JSON.stringify(b.usageDetails));
		} else if (b.usage && typeof b.usage === "object") {
			const u = b.usage as Record<string, unknown>;
			const details: Record<string, number> = {};
			if (typeof u.input === "number") details.input = u.input;
			if (typeof u.output === "number") details.output = u.output;
			if (Object.keys(details).length > 0) push("langfuse.observation.usage_details", JSON.stringify(details));
		}
		if (b.usage && typeof (b.usage as Record<string, unknown>).totalCost === "number") {
			push(
				"langfuse.observation.cost_details",
				JSON.stringify({ total: (b.usage as Record<string, unknown>).totalCost }),
			);
		}
		if (b.metadata && typeof b.metadata === "object") {
			for (const [mk, mv] of Object.entries(b.metadata as Record<string, unknown>)) {
				push(`langfuse.observation.metadata.${mk}`, mv);
			}
		}
		const startNano = isoToUnixNano(b.startTime ?? entry.timestamp);
		const rawEndNano = isoToUnixNano(b.endTime ?? entry.updateTimestamp ?? b.startTime ?? entry.timestamp);
		const endNano = BigInt(rawEndNano) < BigInt(startNano) ? startNano : rawEndNano;
		recordBound(rawTid, BigInt(startNano), BigInt(endNano));
		childSpans.push({
			traceId,
			spanId,
			...(parentSpanId && parentSpanId !== spanId ? { parentSpanId } : {}),
			name: String(b.name ?? entry.type),
			kind: 1,
			startTimeUnixNano: startNano,
			endTimeUnixNano: endNano,
			...(b.level === "ERROR"
				? { status: { code: 2, ...(b.statusMessage ? { message: String(b.statusMessage) } : {}) } }
				: {}),
			attributes: attrs,
		});
	}

	const spans: Record<string, unknown>[] = [];
	// Emit root trace span for each trace-create so trace-level input/output/tags/session always land in v4.
	for (const [rawTid, body] of traceMeta.entries()) {
		const traceId = toHexId(rawTid, 32);
		const rootSpanId = toHexId(rawTid, 16);
		const attrs: Record<string, unknown>[] = [];
		const push = (k: string, v: unknown) => {
			const a = otlpAttr(k, v);
			if (a) attrs.push(a);
		};
		push("langfuse.observation.type", "span");
		if (body.name) push("langfuse.trace.name", body.name);
		if (body.sessionId) push("langfuse.session.id", body.sessionId);
		if (Array.isArray(body.tags) && body.tags.length > 0) push("langfuse.trace.tags", body.tags);
		if (body.input !== undefined) push("langfuse.trace.input", body.input);
		if (body.output !== undefined) push("langfuse.trace.output", body.output);
		if (body.metadata && typeof body.metadata === "object") {
			for (const [mk, mv] of Object.entries(body.metadata as Record<string, unknown>)) {
				push(`langfuse.trace.metadata.${mk}`, mv);
			}
		}
		const bounds = traceBounds.get(rawTid);
		const fallbackNano = isoToUnixNano(body.timestamp);
		const startNano = bounds ? String(bounds.start) : fallbackNano;
		const endNano = bounds ? String(bounds.end > bounds.start ? bounds.end : bounds.start) : fallbackNano;
		spans.push({
			traceId,
			spanId: rootSpanId,
			name: String(body.name ?? "pi:trace"),
			kind: 1,
			startTimeUnixNano: startNano,
			endTimeUnixNano: endNano,
			attributes: attrs,
		});
	}

	spans.push(...childSpans);

	if (spans.length === 0) return null;
	return {
		resourceSpans: [
			{
				resource: { attributes: [{ key: "service.name", value: { stringValue: "h2-workflow" } }] },
				scopeSpans: [{ scope: { name: "h2-workflow/langfuse-trace" }, spans }],
			},
		],
	};
}
