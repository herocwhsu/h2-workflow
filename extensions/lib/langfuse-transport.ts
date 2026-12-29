/** HTTP transport for Langfuse OTLP/ingestion batch delivery and health/auth pings. */

import type { LangfuseConfig } from "./langfuse.ts";
import {
	buildOtlpPayload,
	type IngestionEvent,
	inspectIngestionResponse,
	inspectOtlpResponse,
	isPermanentHttpStatus,
	type OtlpTraceContext,
	toHexId,
} from "./langfuse-otlp.ts";
import type { BatchSendResult } from "./langfuse-spool.ts";

export const DEFAULT_FLUSH_TIMEOUT_MS = 5000;

export interface TransportOptions {
	timeoutMs?: number;
	fetchImpl?: typeof fetch;
}

export interface PingResult {
	ok: boolean;
	severity: "info" | "warning" | "error";
	message: string;
}

export function langfuseAuthHeader(config: Pick<LangfuseConfig, "publicKey" | "secretKey">): string {
	return `Basic ${Buffer.from(`${config.publicKey}:${config.secretKey}`).toString("base64")}`;
}

export function langfuseCfHeaders(
	config: Pick<LangfuseConfig, "cfClientId" | "cfClientSecret">,
): Record<string, string> {
	return config.cfClientId && config.cfClientSecret
		? {
				"CF-Access-Client-Id": config.cfClientId,
				"CF-Access-Client-Secret": config.cfClientSecret,
			}
		: {};
}

export function langfuseBaseHeaders(config: LangfuseConfig): Record<string, string> {
	return {
		"Content-Type": "application/json",
		Authorization: langfuseAuthHeader(config),
		"User-Agent": "h2-workflow/1.0",
		...langfuseCfHeaders(config),
	};
}

export async function sendLangfuseBatch(
	config: LangfuseConfig,
	batch: IngestionEvent[],
	traceContext?: OtlpTraceContext,
	opts?: TransportOptions,
): Promise<BatchSendResult> {
	const fetchFn = opts?.fetchImpl ?? globalThis.fetch;
	const timeoutMs = opts?.timeoutMs ?? DEFAULT_FLUSH_TIMEOUT_MS;
	const baseHeaders = langfuseBaseHeaders(config);

	if (config.apiMode === "otel") {
		const scoreEvents = batch
			.filter((e) => e.type === "score-create")
			.map((e) => ({
				...e,
				body: {
					...e.body,
					...(e.body.traceId ? { traceId: toHexId(e.body.traceId, 32) } : {}),
				},
			}));
		const spanSourceEvents = batch.filter((e) => e.type !== "score-create");
		const otlpPayload = buildOtlpPayload(spanSourceEvents, traceContext);
		const retryable: IngestionEvent[] = [];
		let sent = 0;
		let dropped = 0;
		const errors: string[] = [];

		if (otlpPayload) {
			const emittedSpans =
				(otlpPayload.resourceSpans as Array<{ scopeSpans: Array<{ spans: unknown[] }> }>)[0]?.scopeSpans[0]?.spans
					.length ?? spanSourceEvents.length;
			try {
				const res = await fetchFn(`${config.host}/api/public/otel/v1/traces`, {
					method: "POST",
					headers: { ...baseHeaders, "x-langfuse-ingestion-version": "4" },
					body: JSON.stringify(otlpPayload),
					signal: AbortSignal.timeout(timeoutMs),
				});
				if (!res.ok) {
					errors.push(`OTLP HTTP ${res.status} ${res.statusText}`);
					if (isPermanentHttpStatus(res.status)) dropped += spanSourceEvents.length;
					else retryable.push(...spanSourceEvents);
				} else {
					const check = inspectOtlpResponse(res.status, await res.text());
					if (check.error) {
						errors.push(check.error);
						if (check.retryable) {
							retryable.push(...spanSourceEvents);
						} else if (check.rejectedCount >= emittedSpans) {
							dropped += spanSourceEvents.length;
						} else {
							dropped += check.rejectedCount;
							sent += Math.max(0, emittedSpans - check.rejectedCount);
						}
					} else {
						sent += spanSourceEvents.length;
					}
				}
			} catch (err) {
				errors.push(err instanceof Error ? err.message : String(err));
				retryable.push(...spanSourceEvents);
			}
		}

		if (scoreEvents.length > 0) {
			try {
				const res = await fetchFn(`${config.host}/api/public/ingestion`, {
					method: "POST",
					headers: baseHeaders,
					body: JSON.stringify({ batch: scoreEvents }),
					signal: AbortSignal.timeout(timeoutMs),
				});
				if (!res.ok) {
					errors.push(`Score HTTP ${res.status} ${res.statusText}`);
					if (isPermanentHttpStatus(res.status)) dropped += scoreEvents.length;
					else retryable.push(...scoreEvents);
				} else {
					const check = inspectIngestionResponse(res.status, await res.text(), scoreEvents);
					if (check.error) {
						errors.push(check.error);
						retryable.push(...check.retryEvents);
						dropped += check.droppedCount;
						sent += Math.max(0, scoreEvents.length - check.retryEvents.length - check.droppedCount);
					} else {
						sent += scoreEvents.length;
					}
				}
			} catch (err) {
				errors.push(err instanceof Error ? err.message : String(err));
				retryable.push(...scoreEvents);
			}
		}

		return {
			retryable,
			sent,
			dropped,
			...(errors.length > 0 ? { error: errors.join("; ") } : {}),
		};
	}

	try {
		const res = await fetchFn(`${config.host}/api/public/ingestion`, {
			method: "POST",
			headers: baseHeaders,
			body: JSON.stringify({ batch }),
			signal: AbortSignal.timeout(timeoutMs),
		});
		if (!res.ok) {
			const error = `HTTP ${res.status} ${res.statusText}`;
			return isPermanentHttpStatus(res.status)
				? { retryable: [], sent: 0, dropped: batch.length, error }
				: { retryable: batch, sent: 0, dropped: 0, error };
		}
		const check = inspectIngestionResponse(res.status, await res.text(), batch);
		if (check.error) {
			return {
				retryable: check.retryEvents,
				sent: Math.max(0, batch.length - check.retryEvents.length - check.droppedCount),
				dropped: check.droppedCount,
				error: check.error,
			};
		}
		return { retryable: [], sent: batch.length, dropped: 0 };
	} catch (err) {
		return {
			retryable: batch,
			sent: 0,
			dropped: 0,
			error: err instanceof Error ? err.message : String(err),
		};
	}
}

export async function pingLangfuse(config: LangfuseConfig, opts?: TransportOptions): Promise<PingResult> {
	const fetchFn = opts?.fetchImpl ?? globalThis.fetch;
	const timeoutMs = opts?.timeoutMs ?? DEFAULT_FLUSH_TIMEOUT_MS;
	const cfHeaders = langfuseCfHeaders(config);
	try {
		const healthRes = await fetchFn(`${config.host}/api/public/health`, {
			headers: { ...cfHeaders },
			signal: AbortSignal.timeout(timeoutMs),
		});
		const healthText = await healthRes.text();
		if (!config.publicKey || !config.secretKey) {
			return {
				ok: false,
				severity: "warning",
				message: `Langfuse health (${config.host}): HTTP ${healthRes.status} ${healthText.slice(0, 120)} | auth: not configured`,
			};
		}
		const projRes = await fetchFn(`${config.host}/api/public/ingestion`, {
			method: "POST",
			headers: {
				"Content-Type": "application/json",
				Authorization: langfuseAuthHeader(config),
				...cfHeaders,
			},
			body: JSON.stringify({ batch: [] }),
			signal: AbortSignal.timeout(timeoutMs),
		});
		return {
			ok: projRes.ok,
			severity: projRes.ok ? "info" : "warning",
			message: `Langfuse ping (${config.host}): health=${healthRes.status} | auth=${projRes.status} (${projRes.ok ? "OK" : projRes.statusText})`,
		};
	} catch (err) {
		return {
			ok: false,
			severity: "error",
			message: `Langfuse unreachable (${config.host}): ${err instanceof Error ? err.message : String(err)}`,
		};
	}
}
