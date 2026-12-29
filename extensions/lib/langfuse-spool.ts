/**
 * Disk-spool formatting, pruning, atomic claiming, stale-claim recovery, and draining for Langfuse batches.
 * Keeps concurrent Pi processes from double-sending spooled events.
 */

import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import type { IngestionEvent, OtlpTraceContext } from "./langfuse-otlp.ts";

const MAX_SPOOL_LINES = 500;
const SPOOL_MAX_AGE_MS = 14 * 24 * 60 * 60 * 1000;
const CONTEXT_SPOOL_SUFFIX = ".json.v2";

export const SPOOL_CLAIM_STALE_MS = 5 * 60 * 1000;

export interface SpoolEntry {
	events: IngestionEvent[];
	traceContext?: OtlpTraceContext;
}

export interface BatchSendResult {
	retryable: IngestionEvent[];
	sent: number;
	dropped: number;
	error?: string;
}

export interface SpoolDrainResult {
	sent: number;
	dropped: number;
	clearedError: boolean;
	error?: string;
}

export function spoolDirForHost(agentDir: string, host: string): string {
	const slug =
		host
			.toLowerCase()
			.replace(/^https?:\/\//, "")
			.replace(/[^a-z0-9.-]+/g, "-")
			.replace(/^-+|-+$/g, "")
			.slice(0, 48) || "default";
	return path.join(agentDir, "langfuse-spool", slug);
}

/** Drop spooled batches older than 14 days in every host's spool, including hosts no longer active. */
export function pruneStaleSpools(agentDir: string, now = Date.now()): void {
	const root = path.join(agentDir, "langfuse-spool");
	try {
		for (const slug of fs.readdirSync(root)) {
			const dir = path.join(root, slug);
			let names: string[];
			try {
				names = fs.readdirSync(dir);
			} catch {
				continue;
			}
			for (const name of names) {
				const full = path.join(dir, name);
				try {
					if (now - fs.statSync(full).mtimeMs > SPOOL_MAX_AGE_MS) fs.unlinkSync(full);
				} catch {
					// Ignore concurrent unlink
				}
			}
		}
	} catch {
		// No spool yet
	}
}

function sanitizeTraceContext(raw: unknown): OtlpTraceContext | undefined {
	if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
	const r = raw as Record<string, unknown>;
	const name = typeof r.name === "string" && r.name ? r.name : undefined;
	const sessionId = typeof r.sessionId === "string" && r.sessionId ? r.sessionId : undefined;
	const tags =
		Array.isArray(r.tags) && r.tags.length > 0 && r.tags.every((t) => typeof t === "string")
			? (r.tags as string[])
			: undefined;
	if (!name && !sessionId && !tags) return undefined;
	return {
		...(name ? { name } : {}),
		...(sessionId ? { sessionId } : {}),
		...(tags ? { tags } : {}),
	};
}

function isValidIngestionEvent(item: unknown): item is IngestionEvent {
	if (!item || typeof item !== "object" || Array.isArray(item)) return false;
	const rec = item as Record<string, unknown>;
	return (
		typeof rec.type === "string" &&
		rec.type.length > 0 &&
		Boolean(rec.body) &&
		typeof rec.body === "object" &&
		!Array.isArray(rec.body)
	);
}

export function parseSpoolEntry(parsed: unknown): SpoolEntry | null {
	if (Array.isArray(parsed)) {
		return parsed.length > 0 && parsed.every(isValidIngestionEvent)
			? { events: parsed }
			: null;
	}
	if (parsed && typeof parsed === "object" && Array.isArray((parsed as { events?: unknown }).events)) {
		const events = (parsed as { events: unknown[] }).events;
		if (events.length === 0 || !events.every(isValidIngestionEvent)) return null;
		const traceContext = sanitizeTraceContext((parsed as { traceContext?: unknown }).traceContext);
		return {
			events,
			...(traceContext ? { traceContext } : {}),
		};
	}
	return null;
}

export function serializeSpoolEntry(batch: IngestionEvent[], traceContext?: OtlpTraceContext): string {
	const cleanCtx = sanitizeTraceContext(traceContext);
	return cleanCtx ? JSON.stringify({ events: batch, traceContext: cleanCtx }) : JSON.stringify(batch);
}

export function isSpoolFile(name: string): boolean {
	return !name.startsWith(".") && (name.endsWith(".json") || name.endsWith(CONTEXT_SPOOL_SUFFIX));
}

export function appendSpool(
	agentDir: string,
	host: string,
	batch: IngestionEvent[],
	traceContext?: OtlpTraceContext,
): void {
	if (batch.length === 0) return;
	const dir = spoolDirForHost(agentDir, host);
	try {
		fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
		// Older sessions delete object entries when draining .json files.
		const suffix = traceContext ? CONTEXT_SPOOL_SUFFIX : ".json";
		const name = `${Date.now()}-${process.pid}-${randomUUID().slice(0, 8)}${suffix}`;
		const tmp = path.join(dir, `.${name}.tmp`);
		const dst = path.join(dir, name);
		fs.writeFileSync(tmp, serializeSpoolEntry(batch, traceContext), { mode: 0o600 });
		fs.chmodSync(tmp, 0o600);
		fs.renameSync(tmp, dst);

		const files = fs
			.readdirSync(dir)
			.filter(isSpoolFile)
			.sort();
		if (files.length > MAX_SPOOL_LINES) {
			for (const old of files.slice(0, files.length - MAX_SPOOL_LINES)) {
				try {
					fs.unlinkSync(path.join(dir, old));
				} catch {
					// Ignore concurrent unlink
				}
			}
		}
	} catch {
		// Fail open
	}
}

export function recoverStaleSpoolClaims(dir: string, now = Date.now()): void {
	let entries: string[];
	try {
		entries = fs.readdirSync(dir);
	} catch {
		return;
	}
	for (const name of entries) {
		const match = /^(.*\.json(?:\.v2)?)\.sending\.(.+)$/.exec(name);
		if (!match) continue;
		const claimPath = path.join(dir, name);
		try {
			const parts = match[2].split(".");
			// Format: .sending.<claimEpochMs>.<pid>.<rand> (3 parts); fall back to ctimeMs for legacy names.
			const embeddedMs = parts.length >= 3 && /^\d{10,}$/.test(parts[0]) ? Number(parts[0]) : Number.NaN;
			const claimedAt = Number.isFinite(embeddedMs) ? embeddedMs : fs.statSync(claimPath).ctimeMs;
			if (now - claimedAt < SPOOL_CLAIM_STALE_MS) continue;
			const origPath = path.join(dir, match[1]);
			if (fs.existsSync(origPath)) {
				fs.unlinkSync(claimPath);
			} else {
				fs.renameSync(claimPath, origPath);
			}
		} catch {
			// another process may have moved or removed it
		}
	}
}

export async function drainSpoolDir(
	dir: string,
	sendBatch: (events: IngestionEvent[], traceContext?: OtlpTraceContext) => Promise<BatchSendResult>,
): Promise<SpoolDrainResult> {
	const result: SpoolDrainResult = { sent: 0, dropped: 0, clearedError: false };
	if (!fs.existsSync(dir)) return result;
	recoverStaleSpoolClaims(dir);
	let files: string[];
	try {
		files = fs.readdirSync(dir).filter(isSpoolFile).sort();
	} catch {
		return result;
	}
	for (const file of files) {
		const fullPath = path.join(dir, file);
		const claimPath = `${fullPath}.sending.${Date.now()}.${process.pid}.${randomUUID().slice(0, 8)}`;
		try {
			// Atomic rename claim with embedded claim timestamp prevents duplicate sends even for backlogged batches.
			fs.renameSync(fullPath, claimPath);
		} catch {
			continue;
		}
		let entry: ReturnType<typeof parseSpoolEntry>;
		try {
			entry = parseSpoolEntry(JSON.parse(fs.readFileSync(claimPath, "utf-8")));
			if (!entry) {
				try {
					fs.unlinkSync(claimPath);
				} catch {}
				continue;
			}
		} catch {
			// Quarantine/remove corrupt spool file so it never blocks valid queued batches.
			try {
				fs.unlinkSync(claimPath);
			} catch {}
			continue;
		}
		try {
			const { retryable, sent, dropped, error } = await sendBatch(entry.events, entry.traceContext);
			result.sent += sent;
			result.dropped += dropped;
			if (retryable.length === 0) {
				result.clearedError = dropped === 0;
				try {
					fs.unlinkSync(claimPath);
				} catch {}
			} else {
				result.clearedError = false;
				if (error) result.error = error;
				if (retryable.length < entry.events.length) {
					const tmp = `${fullPath}.${process.pid}.${randomUUID().slice(0, 8)}.tmp`;
					try {
						fs.writeFileSync(tmp, serializeSpoolEntry(retryable, entry.traceContext), { mode: 0o600 });
						fs.chmodSync(tmp, 0o600);
						fs.renameSync(tmp, fullPath);
						fs.unlinkSync(claimPath);
					} catch (rewriteErr) {
						try {
							fs.unlinkSync(tmp);
						} catch {}
						try {
							fs.renameSync(claimPath, fullPath);
						} catch {}
						result.error = rewriteErr instanceof Error ? rewriteErr.message : String(rewriteErr);
					}
				} else {
					try {
						fs.renameSync(claimPath, fullPath);
					} catch {}
				}
				break;
			}
		} catch (err) {
			result.clearedError = false;
			result.error = err instanceof Error ? err.message : String(err);
			try {
				fs.renameSync(claimPath, fullPath);
			} catch {}
			break;
		}
	}
	return result;
}
