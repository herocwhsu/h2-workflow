import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

export const LEDGER_ROTATE_BYTES = 1024 * 1024;
const ROTATE_LOCK_STALE_MS = 30_000;

function tryAcquireRotateLock(lockPath: string): boolean {
	for (let attempt = 0; attempt < 2; attempt += 1) {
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
			if (attempt === 0) {
				try {
					if (Date.now() - fs.statSync(lockPath).mtimeMs > ROTATE_LOCK_STALE_MS) {
						fs.unlinkSync(lockPath);
						continue;
					}
				} catch {
					continue;
				}
			}
			return false;
		}
	}
	return false;
}

export interface LedgerUsage {
	source: "pi-subagent" | "pi-polish" | "pi-compaction";
	role?: string;
	provider: string;
	model: string;
	input?: number;
	output?: number;
	cacheRead?: number;
	cacheWrite?: number;
	costUsd?: number;
}

type Usage = { input?: number; output?: number; cacheRead?: number; cacheWrite?: number; cost?: { total?: number } };
type Model = { provider: string; id: string };

function modelUsage(source: LedgerUsage["source"], model: Model, usage?: Usage): LedgerUsage {
	return { source, provider: model.provider, model: model.id, input: usage?.input ?? 0, output: usage?.output ?? 0, cacheRead: usage?.cacheRead ?? 0, cacheWrite: usage?.cacheWrite ?? 0, costUsd: usage?.cost?.total ?? 0 };
}

export function polishUsage(model: Model, usage?: Usage): LedgerUsage {
	return modelUsage("pi-polish", model, usage);
}

export function compactionUsage(model: Model | undefined, usage?: Usage): LedgerUsage | undefined {
	return model && usage ? modelUsage("pi-compaction", model, usage) : undefined;
}

export function subagentUsage(result: { agent: string; messages: readonly { role: string; provider?: string; model?: string }[]; usage: { input?: number; output?: number; cacheRead?: number; cacheWrite?: number; cost?: number } }): LedgerUsage | undefined {
	const message = result.messages.find((msg) => msg.role === "assistant" && msg.provider && msg.model);
	if (!message?.provider || !message.model) return undefined;
	return { source: "pi-subagent", role: result.agent, provider: message.provider, model: message.model, input: result.usage.input ?? 0, output: result.usage.output ?? 0, cacheRead: result.usage.cacheRead ?? 0, cacheWrite: result.usage.cacheWrite ?? 0, costUsd: result.usage.cost ?? 0 };
}

export function appendUsage(entry: LedgerUsage, file = path.join(process.env.PI_CODING_AGENT_DIR || path.join(os.homedir(), ".pi", "agent"), "state", "usage-ledger.jsonl")): void {
	try {
		fs.mkdirSync(path.dirname(file), { recursive: true });
		const line = JSON.stringify({ ts: new Date().toISOString(), ...entry, input: entry.input ?? 0, output: entry.output ?? 0, cacheRead: entry.cacheRead ?? 0, cacheWrite: entry.cacheWrite ?? 0, costUsd: entry.costUsd ?? 0 }) + "\n";
		fs.appendFileSync(file, line, { mode: 0o600 });
		// Guard rotation with a lockfile and re-check size inside so two processes cannot both rotate and clobber .1.
		if (fs.statSync(file).size > LEDGER_ROTATE_BYTES) {
			const lockPath = `${file}.rotate.lock`;
			if (tryAcquireRotateLock(lockPath)) {
				try {
					if (fs.existsSync(file) && fs.statSync(file).size > LEDGER_ROTATE_BYTES) {
						fs.renameSync(file, `${file}.1`);
					}
				} finally {
					try {
						fs.unlinkSync(lockPath);
					} catch {
						// best effort
					}
				}
			}
		}
	} catch {
		// best-effort: usage accounting must never break the caller
	}
}
