/**
 * Cache of the models this host can actually run subagents on
 * (`~/.pi/agent/state/host-models.json`). Filled from a fresh `pi --list-models`,
 * which is what a child pi sees, and refined by failures at run time. Re-probed
 * only when missing, when the session's model inventory changes, or after a failure.
 */

import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import { redactSecrets } from "./redact.ts";

/** A model that failed (no key, auth rejected) is retried after a day: the key may have been fixed. */
const UNUSABLE_TTL_MS = 24 * 60 * 60 * 1000;
const LOCK_STALE_MS = 10_000;
const LOCK_WAIT_MS = 500;

export interface HostModels {
	schemaVersion: 1;
	probedAt: string;
	/** Fingerprint of the session's model inventory the probe was taken against. */
	inventory: string;
	usable: string[];
	/** Models that failed at run time (no key, auth rejected, not found), with why and when. */
	unusable: Record<string, { reason: string; at: string; until: string }>;
	/** The fresh probe failed; `usable` is the session inventory instead. */
	probeFailed?: boolean;
}

export function parseListModels(stdout: string): string[] {
	const specs: string[] = [];
	for (const line of stdout.split("\n").slice(1)) {
		const [provider, model] = line.trim().split(/\s+/);
		if (provider && model) specs.push(`${provider}/${model}`);
	}
	return specs;
}

export function inventoryFingerprint(specs: string[]): string {
	return [...specs].sort().join(",");
}

export function needsProbe(file: HostModels | undefined, inventory: string): boolean {
	return !file || file.inventory !== inventory;
}

export function applyProbe(usable: string[], inventory: string, now: string, previous?: HostModels): HostModels {
	const keepMarks = previous && previous.inventory === inventory;
	return {
		schemaVersion: 1,
		probedAt: now,
		inventory,
		usable: [...usable],
		unusable: keepMarks ? { ...previous.unusable } : {},
	};
}

export function markUnusable(file: HostModels, spec: string, reason: string, now: string): HostModels {
	const until = new Date(Date.parse(now) + UNUSABLE_TTL_MS).toISOString();
	const mark = { reason: redactSecrets(reason).slice(0, 200), at: now, until };
	return { ...file, unusable: { ...file.unusable, [spec]: mark } };
}

export function usableModels(file: HostModels, now: string): string[] {
	const t = Date.parse(now);
	return file.usable.filter((s) => {
		const mark = file.unusable[s];
		return !mark || !(Date.parse(mark.until) > t);
	});
}

export function readHostModels(file: string): HostModels | undefined {
	try {
		const parsed = JSON.parse(fs.readFileSync(file, "utf-8")) as HostModels;
		if (parsed?.schemaVersion !== 1 || !Array.isArray(parsed.usable)) return undefined;
		return { ...parsed, unusable: parsed.unusable ?? {} };
	} catch {
		return undefined;
	}
}

export function writeHostModels(file: string, data: HostModels): void {
	fs.mkdirSync(path.dirname(file), { recursive: true });
	const tmp = `${file}.${process.pid}.${randomUUID().slice(0, 8)}.tmp`;
	fs.writeFileSync(tmp, `${JSON.stringify(data, null, 2)}\n`, { mode: 0o600 });
	fs.renameSync(tmp, file);
}

function acquireFileLock(lockPath: string): boolean {
	const deadline = Date.now() + LOCK_WAIT_MS;
	while (true) {
		try {
			const fd = fs.openSync(lockPath, "wx", 0o600);
			try {
				fs.writeSync(fd, `${process.pid}\n`);
			} finally {
				fs.closeSync(fd);
			}
			return true;
		} catch (err) {
			if ((err as NodeJS.ErrnoException)?.code !== "EEXIST") return false;
			let retryImmediately = false;
			try {
				if (Date.now() - fs.statSync(lockPath).mtimeMs > LOCK_STALE_MS) {
					fs.unlinkSync(lockPath);
					retryImmediately = true;
				}
			} catch (staleErr) {
				if ((staleErr as NodeJS.ErrnoException)?.code === "ENOENT") retryImmediately = true;
			}
			if (Date.now() >= deadline) return false;
			if (!retryImmediately) {
				Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 15);
			}
		}
	}
}

export function updateHostModels(
	file: string,
	mutator: (current: HostModels | undefined) => HostModels,
): HostModels {
	fs.mkdirSync(path.dirname(file), { recursive: true });
	const lockPath = `${file}.lock`;
	if (!acquireFileLock(lockPath)) {
		throw new Error(`Timed out acquiring lock ${lockPath}`);
	}
	try {
		const next = mutator(readHostModels(file));
		writeHostModels(file, next);
		return next;
	} finally {
		try {
			fs.unlinkSync(lockPath);
		} catch {
			// best effort
		}
	}
}
