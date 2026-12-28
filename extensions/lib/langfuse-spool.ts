/**
 * Atomic disk-spool claiming, stale-claim recovery, and draining for Langfuse batches.
 * Keeps concurrent Pi processes from double-sending spooled events.
 */

import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import {
	type IngestionEvent,
	isSpoolFile,
	type OtlpTraceContext,
	parseSpoolEntry,
	serializeSpoolEntry,
} from "./langfuse.ts";

export const SPOOL_CLAIM_STALE_MS = 5 * 60 * 1000;

export interface BatchSendResult {
	retryable: IngestionEvent[];
	sent: number;
	dropped: number;
}

export interface SpoolDrainResult {
	sent: number;
	dropped: number;
	clearedError: boolean;
	error?: string;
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
			const { retryable, sent, dropped } = await sendBatch(entry.events, entry.traceContext);
			result.sent += sent;
			result.dropped += dropped;
			if (retryable.length === 0) {
				result.clearedError = dropped === 0;
				try {
					fs.unlinkSync(claimPath);
				} catch {}
			} else {
				result.clearedError = false;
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
